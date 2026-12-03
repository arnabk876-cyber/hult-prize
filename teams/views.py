from .google_sheets import sync_registration
import csv
import re
import uuid
from datetime import timedelta

from django.conf import settings
from django.contrib import messages
from django.contrib.auth import authenticate, login, logout
from django.contrib.auth.models import User
from django.contrib.auth.tokens import default_token_generator
from django.core.mail import EmailMultiAlternatives
from django.db import transaction
from django.shortcuts import HttpResponse, redirect, render
from django.template.loader import render_to_string
from django.utils import timezone
from django.utils.encoding import force_bytes, force_str
from django.utils.html import strip_tags
from django.utils.http import urlsafe_base64_decode, urlsafe_base64_encode

from .models import (
    Faq,
    RegistrationsOpen,
    Speaker,
    SpeakersFaq,
    Team,
    TeamMember,
    UnverifiedTeamMember,
)

NITDGP_EMAIL_PATTERN = re.compile(
    r"^[a-zA-Z0-9._%+-]+@([a-zA-Z0-9.-]+\.)?nitdgp\.ac\.in$",
    re.IGNORECASE,
)


def is_registration_open():
    registration_status = RegistrationsOpen.objects.first()
    return bool(registration_status and registration_status.is_open)


def _build_site_url(request, path):
    site_url = getattr(settings, "SITE_URL", "")
    if site_url:
        return f"{site_url.rstrip('/')}{path}"
    if request is not None:
        return request.build_absolute_uri(path)
    return f"https://hult.edcnitd.co.in{path}"


def _send_templated_email(subject, recipient_list, context):
    html_message = render_to_string("sendemail.html", context)
    plain_message = strip_tags(html_message)
    email = EmailMultiAlternatives(
        subject,
        plain_message,
        settings.EMAIL_HOST_USER,
        recipient_list,
    )
    email.attach_alternative(html_message, "text/html")
    email.send()


def _sync_team_member_placeholders(team):
    TeamMember.objects.filter(team=team, email="").delete()
    filled_count = TeamMember.objects.filter(team=team).count()
    for _ in range(max(0, 3 - filled_count)):
        TeamMember.objects.create(
            team=team, first_name="", last_name="", phone_no="", email=""
        )


def _refresh_join_cooldown(team_from):
    if team_from.can_request:
        return

    now = timezone.now()
    if (now - team_from.can_request_timestamp) >= timedelta(hours=24):
        team_from.can_request = True
        team_from.can_request_timestamp = now
        team_from.request_sent_to = ""
        team_from.save()
        return

    if team_from.request_sent_to:
        target_team = Team.objects.filter(auth_token=team_from.request_sent_to).first()
        if target_team:
            member_count = (
                TeamMember.objects.filter(team=target_team).exclude(email="").count()
            )
            if member_count >= 3:
                team_from.can_request = True
                team_from.can_request_timestamp = now
                team_from.request_sent_to = ""
                team_from.save()


def home(request):
    return render(request, "home.html")


def team(request):
    if not request.user.is_authenticated:
        return redirect("/")
    team_obj = Team.objects.filter(user=request.user).first()
    if team_obj is None:
        messages.error(request, "No team profile found for this account.")
        return redirect("/")
    if not team_obj.is_leader:
        return redirect("/join-team")
    return redirect("/create-team")


def createTeam(request):
    if not request.user.is_authenticated:
        return redirect("/login")

    if not is_registration_open():
        messages.warning(request, "Registration is now closed")
        return redirect("/join-team")

    team_obj = Team.objects.filter(user=request.user).first()
    if team_obj is None:
        messages.error(request, "No team profile found for this account.")
        return redirect("/")

    if TeamMember.objects.filter(email__iexact=request.user.email).exists():
        messages.warning(
            request, "You are already part of a team and cannot create a new team."
        )
        return redirect("/my-team")

    if request.method == "POST":
        team_name = (request.POST.get("team_name") or "").strip()
        if not team_name:
            messages.error(request, "Team name is required")
            return redirect("/create-team")

        submitted_members = []
        for idx in range(1, 4):
            submitted_members.append(
                {
                    "first_name": (request.POST.get(f"fname-{idx}") or "").strip(),
                    "last_name": (request.POST.get(f"lname-{idx}") or "").strip(),
                    "email": (request.POST.get(f"email-{idx}") or "").strip(),
                    "phone_no": (request.POST.get(f"phone-{idx}") or "").strip(),
                }
            )

        all_emails_empty = all(m["email"] == "" for m in submitted_members)
        all_phones_empty = all(m["phone_no"] == "" for m in submitted_members)
        existing_members = TeamMember.objects.filter(team=team_obj).exclude(email="")

        if all_emails_empty and all_phones_empty and not existing_members.exists():
            TeamMember.objects.filter(team=team_obj).delete()
            UnverifiedTeamMember.objects.filter(team=team_obj).delete()
            team_obj.is_leader = False
            team_obj.team_name = ""
            team_obj.save()
            messages.warning(
                request,
                "Team deleted. Now you can join other team or create again",
            )
            return redirect("/join-team")

        non_empty_emails = [
            m["email"].lower() for m in submitted_members if m["email"] != ""
        ]
        if len(non_empty_emails) != len(set(non_empty_emails)):
            messages.error(request, "Email cannot be same")
            return redirect("/create-team")

        leader_email_lower = (team_obj.user.email or "").lower()
        if leader_email_lower and leader_email_lower in non_empty_emails:
            messages.error(request, "Email cannot be same")
            return redirect("/create-team")

        existing_emails = {m.email.lower() for m in existing_members}
        new_members = [
            m
            for m in submitted_members
            if m["email"] != "" and m["email"].lower() not in existing_emails
        ]

        for m in submitted_members:
            if m["email"] == "" and (
                m["first_name"] != "" or m["last_name"] != "" or m["phone_no"] != ""
            ):
                messages.error(request, "Email is required for every team member")
                return redirect("/create-team")

        for m in new_members:
            if not m["first_name"] or not m["last_name"] or not m["phone_no"]:
                messages.error(
                    request,
                    "First name, last name, and phone number are required for every invited member",
                )
                return redirect("/create-team")
            if len(m["phone_no"]) > 10:
                messages.error(request, "Phone number must be at most 10 characters")
                return redirect("/create-team")
            if (
                TeamMember.objects.filter(email__iexact=m["email"])
                .exclude(team=team_obj)
                .exists()
                or Team.objects.filter(
                    user__email__iexact=m["email"], is_leader=True
                ).exists()
            ):
                messages.error(
                    request, f"{m['email']} is already part of another team"
                )
                return redirect("/create-team")

        if existing_members.count() + len(new_members) > 3:
            messages.error(request, "Maximum 4 members allowed in a team")
            return redirect("/create-team")

        team_obj.team_name = team_name
        team_obj.is_leader = True
        team_obj.save()

        invited_count = 0
        for m in new_members:
            invite_token = str(uuid.uuid4())
            invite_link = _build_site_url(
                request, f"/leader-invitation/{invite_token}"
            )
            subject = f"Invitation to Join Team {team_name} - Hult Prize"
            context = {
                "link": invite_link,
                "request": f"Invitation to join {request.user.first_name} {request.user.last_name}'s team. Click on the button to join",
                "button_name": "Join",
                "subject": subject,
            }
            _send_templated_email(subject, [m["email"]], context)

            UnverifiedTeamMember.objects.filter(
                team=team_obj, email__iexact=m["email"]
            ).delete()
            UnverifiedTeamMember.objects.create(
                team=team_obj,
                first_name=m["first_name"],
                last_name=m["last_name"],
                email=m["email"],
                phone_no=m["phone_no"],
                token=invite_token,
            )
            invited_count += 1

        if invited_count > 0:
            messages.success(
                request, "Invitation to join has been sent to the submitted email/s"
            )
            messages.warning(
                request, "After the invitation has been accepted, it will be visible here"
            )
        else:
            messages.success(request, "Team details updated successfully")
        return redirect("/create-team")

    team_members = TeamMember.objects.filter(team=team_obj).all()
    return render(
        request, "create-team.html", {"team_members": team_members, "team": team_obj}
    )


def leaderInvitation(request, token):
    if request.method != "GET":
        return redirect("/")

    unverified = UnverifiedTeamMember.objects.filter(token=token).first()
    if unverified is None:
        messages.error(request, "Invalid or expired invitation link.")
        return redirect("/")

    first_name = unverified.first_name
    last_name = unverified.last_name
    team_obj = unverified.team
    email = unverified.email
    phone_no = unverified.phone_no

    tm_count = TeamMember.objects.filter(team=team_obj).exclude(email="").count()
    if tm_count >= 3:
        unverified.delete()
        messages.error(request, "Already 4 members in the team")
        return redirect("/")

    if TeamMember.objects.filter(team=team_obj, email__iexact=email).exists():
        unverified.delete()
        messages.error(request, "Email cannot be same")
        return redirect("/")

    if (
        TeamMember.objects.filter(email__iexact=email).exists()
        or Team.objects.filter(user__email__iexact=email, is_leader=True).exists()
    ):
        unverified.delete()
        messages.error(request, "You are already part of another team")
        return redirect("/")

    TeamMember.objects.create(
        team=team_obj,
        first_name=first_name,
        last_name=last_name,
        email=email,
        phone_no=phone_no,
    )
    _sync_team_member_placeholders(team_obj)
    team_obj.is_leader = True
    team_obj.save()

    subject = "Invitation Accepted - Hult Prize"
    context = {
        "link": _build_site_url(request, "/login"),
        "request": f"{first_name} {last_name} has successfully joined your Team {team_obj.team_name}. Click on the button below to login :",
        "button_name": "Login",
        "subject": subject,
    }
    _send_templated_email(subject, [team_obj.user.email], context)
    unverified.delete()
    messages.success(request, "You have successfully joined the team")
    return redirect("/")


def handleLogin(request):
    if request.method == "POST":
        username = (request.POST.get("username") or "").strip()
        password = request.POST.get("password") or ""
        user_obj = User.objects.filter(username=username).first()
        if user_obj is None:
            messages.error(request, "User not found")
            return redirect("/login")
        team_obj = Team.objects.filter(user=user_obj).first()
        if team_obj is not None and not team_obj.is_verified:
            messages.info(
                request, "Profile is not verified yet. Please check your mail"
            )
            return redirect("/login")
        user = authenticate(username=username, password=password)
        if user is None:
            messages.error(request, "Wrong password or username")
            return redirect("/login")
        login(request, user)
        if team_obj is None:
            return redirect("/")
        if not team_obj.is_leader:
            return redirect("/join-team")
        return redirect("/create-team")

    if request.user.is_authenticated:
        team_obj = Team.objects.filter(user=request.user).first()
        if team_obj and not team_obj.is_leader:
            return redirect("/join-team")
        if team_obj:
            return redirect("/create-team")
        return redirect("/")
    return render(request, "login.html")


def handleLogout(request):
    if request.method == "POST":
        logout(request)
        messages.success(request, "Logged out successfully")
        return redirect("/")
    return HttpResponse("404 - Page not found", status=404)


def handleSignUp(request):
    if request.method == "POST":
        if not is_registration_open():
            messages.warning(request, "Registration is now closed")
            return redirect("/")

        username = (request.POST.get("username") or "").strip()
        email = (request.POST.get("email") or "").strip()
        first_name = (request.POST.get("first_name") or "").strip()
        last_name = (request.POST.get("last_name") or "").strip()
        password1 = request.POST.get("password1") or ""
        password2 = request.POST.get("password2") or ""
        phone_no = (request.POST.get("phone-no") or "").strip()

        if not username:
            messages.warning(request, "Username is required")
            return redirect("/signup")
        if not NITDGP_EMAIL_PATTERN.match(email):
            messages.warning(
                request, "Please use a valid nitdgp.ac.in email address."
            )
            return redirect("/signup")
        if User.objects.filter(username=username).exists():
            messages.warning(request, "Username is already taken")
            return redirect("/signup")
        if User.objects.filter(email__iexact=email).exists():
            messages.warning(request, "Email is already taken.")
            return redirect("/signup")
        if not password1 or password1 != password2:
            messages.warning(request, "Passwords do not match")
            return redirect("/signup")
        if not phone_no or len(phone_no) > 10:
            messages.warning(
                request, "Please enter a valid phone number (up to 10 digits)."
            )
            return redirect("/signup")

        try:
            with transaction.atomic():
                user = User.objects.create_user(username, email, password1)
                user.first_name = first_name
                user.last_name = last_name
                user.save()
                auth_token = str(uuid.uuid4())
                team = Team.objects.create(
                    user=user,
                    auth_token=auth_token,
                    leader_phone_no=phone_no,
                    is_leader=False,
                )
                sendMail(email, auth_token, request=request)
                transaction.on_commit(
                    lambda u=user, t=team: sync_registration(u, t)
                )
            return redirect("/token")
        except Exception:
            messages.error(request, "Error occurred while creating your account.")
            return redirect("/signup")

    if not is_registration_open():
        messages.warning(request, "Registration is now closed")
        return redirect("/login")
    if request.user.is_authenticated:
        team_obj = Team.objects.filter(user=request.user).first()
        if team_obj and not team_obj.is_leader:
            return redirect("/join-team")
        if team_obj:
            return redirect("/create-team")
        return redirect("/")
    return render(request, "signup.html")


def token(request):
    return render(request, "token.html")


def error(request):
    return render(request, "404.html")


def sendMail(email, token, request=None):
    subject = "Verify your account - Hult Prize"
    verify_link = _build_site_url(request, f"/verify/{token}")
    context = {
        "link": verify_link,
        "request": "Please click the link to verify your account",
        "button_name": "Verify Email",
        "subject": subject,
        "pre_registration_link": "https://www.hultprize.org/startup-pre-registration-is-now-open/",
    }
    _send_templated_email(subject, [email], context)


def send_registration_reminder(user):
    subject = "Reminder: Complete Your Registration for Hult Prize"
    context = {
        "link": "https://hult.edcnitd.co.in/join-team",
        "request": f"Dear {user.first_name}, please complete your registration for the Hult Prize. Click on the button to complete your registration.",
        "button_name": "Complete Registration",
        "subject": subject,
        "pre_registration_link": "https://www.hultprize.org/startup-pre-registration-is-now-open/",
    }
    _send_templated_email(subject, [user.email], context)


def send_reminders_to_users():
    users_to_remind = User.objects.filter(is_active=True)
    for user in users_to_remind:
        send_registration_reminder(user)


def verify(request, auth_token):
    try:
        team_obj = Team.objects.filter(auth_token=auth_token).first()
        if team_obj:
            if team_obj.is_verified:
                messages.success(request, "Your account is already verified")
                return redirect("/")
            team_obj.is_verified = True
            team_obj.save()
            messages.success(request, "Your account has been verified")
            return redirect("/login")
        return redirect("/error")
    except Exception:
        return redirect("/")


def teamsCSV(request):
    if not request.user.is_authenticated:
        return redirect("/login")

    if not request.user.is_staff and not request.user.is_superuser:
        messages.error(request, "You don't have permission to access this page.")
        return redirect("/")

    response = HttpResponse(content_type="text/csv")
    response["Content-Disposition"] = 'attachment; filename="teams.csv"'
    writer = csv.writer(response)

    # Team formed
    writer.writerow(["Team name", "Team Members", "Email", "Phone No."])
    for team_obj in Team.objects.select_related("user").all():
        team_members = TeamMember.objects.filter(team=team_obj).exclude(email="")
        if team_members.exists():
            writer.writerow(
                [
                    team_obj.team_name,
                    f"{team_obj.user.first_name} {team_obj.user.last_name} (Leader)",
                    team_obj.user.email,
                    team_obj.leader_phone_no,
                ]
            )
            for team_member in team_members:
                writer.writerow(
                    [
                        team_obj.team_name,
                        f"{team_member.first_name} {team_member.last_name}",
                        team_member.email,
                        team_member.phone_no,
                    ]
                )
            writer.writerow([])

    writer.writerow([])
    writer.writerow(["Registered but not part of a team"])
    writer.writerow([])

    # Team not formed
    writer.writerow(["Name", "Email", "Phone No."])
    for team_obj in Team.objects.select_related("user").all():
        has_members = (
            TeamMember.objects.filter(team=team_obj).exclude(email="").exists()
        )
        is_member_elsewhere = TeamMember.objects.filter(
            email__iexact=team_obj.user.email
        ).exists()
        if not has_members and not is_member_elsewhere:
            writer.writerow(
                [
                    f"{team_obj.user.first_name} {team_obj.user.last_name}",
                    team_obj.user.email,
                    team_obj.leader_phone_no,
                ]
            )
    return response


def faqs(request):
    faq_list = Faq.objects.all()
    return render(request, "faqs.html", {"faqs": faq_list})


def speakers(request):
    speaker_list = Speaker.objects.all().order_by("year").reverse()
    unique_years = (
        Speaker.objects.values_list("year", flat=True)
        .order_by("year")
        .reverse()
        .distinct()
    )
    data = []
    for spk in speaker_list:
        speaker_faqs = SpeakersFaq.objects.filter(speaker=spk).all()
        faq = [
            {"question": q.question, "answer": q.answer} for q in speaker_faqs
        ]
        data.append(faq)
    return render(
        request,
        "speakers.html",
        {"speakers": speaker_list, "data": data, "uniqueyears": unique_years},
    )


def joinTeam(request):
    if request.method == "POST":
        if not request.user.is_authenticated:
            return redirect("/login")

        if not is_registration_open():
            messages.warning(request, "Registration is now closed")
            return redirect("/join-team")

        team_from = Team.objects.filter(user=request.user).first()
        if not team_from:
            messages.error(
                request, "No team found for your account. Please contact support."
            )
            return redirect("/")

        if team_from.is_leader:
            messages.warning(
                request,
                "You are Team Leader so you cannot join other team. Remove all members from your team to be able join other teams",
            )
            return redirect("/join-team")

        if TeamMember.objects.filter(email__iexact=request.user.email).exists():
            messages.warning(
                request,
                "You are already in a team so you cannot join other team.",
            )
            return redirect("/join-team")

        auth_token = (request.POST.get("auth_token") or "").strip()
        target_team = Team.objects.filter(auth_token=auth_token).first()
        if not target_team or target_team == team_from:
            messages.error(request, "Invalid team selected.")
            return redirect("/join-team")

        if (
            TeamMember.objects.filter(team=target_team).exclude(email="").count()
            >= 3
        ):
            messages.error(request, "This team already has 4 members.")
            return redirect("/join-team")

        _refresh_join_cooldown(team_from)
        if not team_from.can_request:
            messages.error(request, "Request can be sent only once in 24 hours")
            return redirect("/join-team")

        full_name = f"{request.user.first_name} {request.user.last_name}".strip()
        subject = f"Request to join your team - {full_name}"
        accept_link = _build_site_url(
            request, f"/accept-invitation/{team_from.auth_token}"
        )
        context = {
            "link": accept_link,
            "request": f"{full_name} would like to join your team.\nClick on the link to add",
            "button_name": "Accept Invite",
            "subject": subject,
        }
        _send_templated_email(subject, [target_team.user.email], context)

        team_from.can_request = False
        team_from.can_request_timestamp = timezone.now()
        team_from.request_sent_to = auth_token
        team_from.save()
        messages.success(
            request,
            "Your request to join the team has been sent. Please wait for the leader to accept it",
        )
        return redirect("/join-team")

    if not request.user.is_authenticated:
        return redirect("/")

    try:
        teams_qs = Team.objects.exclude(user=request.user).exclude(team_name="")
        data = []
        team_from = Team.objects.filter(user=request.user).first()

        if not team_from:
            messages.error(
                request, "No team found for your account. Please contact support."
            )
            return redirect("/")

        _refresh_join_cooldown(team_from)
        already_in_team = TeamMember.objects.filter(
            email__iexact=request.user.email
        ).exists()

        for team_obj in teams_qs:
            team_members = TeamMember.objects.filter(team=team_obj).exclude(
                email=""
            )
            if team_members.exists():
                data.append(
                    {
                        "team_name": team_obj.team_name,
                        "leader": f"{team_obj.user.first_name} {team_obj.user.last_name}",
                        "auth_token": team_obj.auth_token,
                        "team_member": team_members,
                        "is_leader": team_from.is_leader,
                        "can_request": team_from.can_request,
                        "already_in_team": already_in_team,
                        "no_of_members": team_members.count(),
                    }
                )
        return render(request, "join-team.html", {"data": data})
    except Exception:
        messages.error(request, "An error occurred. Please try again.")
        return redirect("/")


def myTeam(request):
    if not request.user.is_authenticated:
        return redirect("/")

    my_member = TeamMember.objects.filter(email__iexact=request.user.email).first()
    data = []
    if my_member is None:
        my_team = Team.objects.filter(user=request.user).first()
        if my_team is not None:
            team_data = TeamMember.objects.filter(team=my_team).exclude(email="")
            if my_team.team_name or team_data.exists():
                data.append(
                    {
                        "team_name": my_team.team_name,
                        "team_leader": f"{my_team.user.first_name} {my_team.user.last_name}".strip(),
                        "team_members": team_data,
                    }
                )
    else:
        team_data = TeamMember.objects.filter(team=my_member.team).exclude(email="")
        data.append(
            {
                "team_name": my_member.team.team_name,
                "team_leader": f"{my_member.team.user.first_name} {my_member.team.user.last_name}".strip(),
                "team_members": team_data,
            }
        )
    return render(request, "my-team.html", {"my_team": data})


def acceptInvitation(request, auth_token):
    if not request.user.is_authenticated:
        messages.error(request, "Please login first to add team member")
        return redirect("/login")

    requester_team = Team.objects.filter(auth_token=auth_token).first()
    leader_team = Team.objects.filter(user=request.user).first()

    if not requester_team or not leader_team:
        messages.error(request, "Invalid invitation link.")
        return redirect("/create-team")

    if requester_team == leader_team:
        messages.error(request, "You cannot add yourself as a team member.")
        return redirect("/create-team")

    if (
        requester_team.is_leader
        or TeamMember.objects.filter(
            email__iexact=requester_team.user.email
        ).exists()
    ):
        messages.error(request, "This user is already part of a team.")
        return redirect("/create-team")

    member_count = (
        TeamMember.objects.filter(team=leader_team).exclude(email="").count()
    )
    if member_count < 3:
        TeamMember.objects.create(
            team=leader_team,
            first_name=requester_team.user.first_name,
            last_name=requester_team.user.last_name,
            phone_no=requester_team.leader_phone_no,
            email=requester_team.user.email,
        )
        UnverifiedTeamMember.objects.filter(
            team=leader_team, email__iexact=requester_team.user.email
        ).delete()
        _sync_team_member_placeholders(leader_team)
        leader_team.is_leader = True
        leader_team.save()

        subject = "Request accepted - Hult Prize"
        context = {
            "link": _build_site_url(request, "/login"),
            "request": f"Your request to join the team, {leader_team.team_name}, has been accepted. Click on the button below to login :",
            "button_name": "Login",
            "subject": subject,
        }
        _send_templated_email(subject, [requester_team.user.email], context)
        messages.success(request, "Member added successfully")
        return redirect("/create-team")

    messages.error(request, "4 Members already in the team")
    return redirect("/create-team")


def forgotPassword(request):
    if request.method == "POST":
        email = (request.POST.get("email") or "").strip()
        user = User.objects.filter(email__iexact=email).first()
        if user is None:
            messages.error(request, "No user found with this email.")
            return redirect("request_password_reset")

        reset_token = default_token_generator.make_token(user)
        uidb64 = urlsafe_base64_encode(force_bytes(user.pk))
        link = request.build_absolute_uri(
            f"/request-password-reset/confirm/{uidb64}/{reset_token}/"
        )

        subject = "Reset Password - Hult Prize"
        context = {
            "link": link,
            "request": "You have requested to reset your password. Click the button below to proceed:",
            "button_name": "Reset Password",
            "subject": subject,
        }
        _send_templated_email(subject, [user.email], context)
        return redirect("reset-token")

    return render(request, "forgotpassword.html")


def resettoken(request):
    return render(request, "reset-token.html")


def reset_password_confirm(request, uidb64, token):
    try:
        uid = force_str(urlsafe_base64_decode(uidb64))
        user = User.objects.get(pk=uid)
    except (TypeError, ValueError, OverflowError, User.DoesNotExist):
        user = None

    if user is not None and default_token_generator.check_token(user, token):
        if request.method == "POST":
            password1 = request.POST.get("password1") or ""
            password2 = request.POST.get("password2") or ""
            if not password1:
                messages.warning(request, "Password cannot be empty")
                return render(request, "password_reset.html")
            if password1 == password2:
                user.set_password(password1)
                user.save()
                messages.success(request, "Password Updated")
                return redirect("/login")
            messages.warning(request, "Passwords do not match")
            return render(request, "password_reset.html")
        return render(request, "password_reset.html")

    messages.error(request, "Password reset link is invalid.")
    return redirect("request_password_reset")
