from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth.models import User
from django.contrib.auth.tokens import default_token_generator
from django.core import mail
from django.test import TestCase
from django.utils import timezone
from django.utils.encoding import force_bytes
from django.utils.http import urlsafe_base64_encode

from .models import (
    Faq,
    RegistrationsOpen,
    Team,
    TeamMember,
    UnverifiedTeamMember,
)


class TeamFlowsTestCase(TestCase):
    def setUp(self):
        RegistrationsOpen.objects.create(is_open=True)
        Faq.objects.create(question="Sample Q?", answer="Sample A.")

        self.leader_user = User.objects.create_user(
            username="leader1",
            email="leader1@nitdgp.ac.in",
            password="password123",
            first_name="Leader",
            last_name="One",
        )
        self.leader_team = Team.objects.create(
            user=self.leader_user,
            auth_token="leader-token-1",
            is_verified=True,
            team_name="AlphaTeam",
            leader_phone_no="9876543210",
            is_leader=True,
        )

        self.member_user = User.objects.create_user(
            username="member1",
            email="member1@nitdgp.ac.in",
            password="password123",
            first_name="Member",
            last_name="One",
        )
        self.member_team = Team.objects.create(
            user=self.member_user,
            auth_token="member-token-1",
            is_verified=True,
            leader_phone_no="9876543211",
            is_leader=False,
        )

    def test_public_pages_render(self):
        for url in [
            "/",
            "/faqs",
            "/speakers",
            "/login",
            "/signup",
            "/token",
            "/error",
            "/request-password-reset",
            "/reset-token",
        ]:
            resp = self.client.get(url)
            self.assertEqual(resp.status_code, 200, f"Failed for {url}")

    def test_signup_validation_and_verification(self):
        # Reject non-nitdgp email
        resp = self.client.post(
            "/signup",
            {
                "username": "outsider",
                "email": "outsider@gmail.com",
                "first_name": "Out",
                "last_name": "Sider",
                "password1": "pass1234",
                "password2": "pass1234",
                "phone-no": "9999999999",
            },
        )
        self.assertRedirects(resp, "/signup")
        self.assertFalse(User.objects.filter(username="outsider").exists())

        # Valid signup
        resp = self.client.post(
            "/signup",
            {
                "username": "student1",
                "email": "Student1@NITDGP.AC.IN",
                "first_name": "Stu",
                "last_name": "Dent",
                "password1": "pass1234",
                "password2": "pass1234",
                "phone-no": "9999999999",
            },
        )
        self.assertRedirects(resp, "/token")
        self.assertEqual(len(mail.outbox), 1)
        user = User.objects.get(username="student1")
        team = Team.objects.get(user=user)
        self.assertFalse(team.is_verified)

        # Unverified user cannot log in
        login_resp = self.client.post(
            "/login", {"username": "student1", "password": "pass1234"}
        )
        self.assertRedirects(login_resp, "/login")

        # Verify token
        verify_resp = self.client.get(f"/verify/{team.auth_token}")
        self.assertRedirects(verify_resp, "/login")
        team.refresh_from_db()
        self.assertTrue(team.is_verified)

        # Invalid token goes to /error
        self.assertRedirects(self.client.get("/verify/nonexistent"), "/error")

    def test_signup_atomic_rollback_on_mail_error(self):
        with patch("teams.views.sendMail", side_effect=RuntimeError("SMTP down")):
            resp = self.client.post(
                "/signup",
                {
                    "username": "rollbackuser",
                    "email": "rollback@nitdgp.ac.in",
                    "first_name": "Roll",
                    "last_name": "Back",
                    "password1": "pass1234",
                    "password2": "pass1234",
                    "phone-no": "9999999999",
                },
            )
        self.assertRedirects(resp, "/signup")
        self.assertFalse(User.objects.filter(username="rollbackuser").exists())

    def test_superuser_without_team_does_not_crash(self):
        admin = User.objects.create_superuser("adminuser", "admin@nitdgp.ac.in", "adminpass")
        resp = self.client.post(
            "/login", {"username": "adminuser", "password": "adminpass"}
        )
        self.assertRedirects(resp, "/")
        self.assertRedirects(self.client.get("/team"), "/")
        self.assertEqual(self.client.get("/my-team").status_code, 200)
        self.assertEqual(admin.is_superuser, True)

    def test_create_team_and_leader_invitation(self):
        # Unauthenticated POST redirects to login
        resp = self.client.post("/create-team", {"team_name": "Test"})
        self.assertRedirects(resp, "/login")

        self.client.force_login(self.leader_user)
        resp = self.client.post(
            "/create-team",
            {
                "team_name": "AlphaTeam",
                "fname-1": "Inv",
                "lname-1": "One",
                "email-1": "inv1@nitdgp.ac.in",
                "phone-1": "9111111111",
                "fname-2": "",
                "lname-2": "",
                "email-2": "",
                "phone-2": "",
                "fname-3": "",
                "lname-3": "",
                "email-3": "",
                "phone-3": "",
            },
        )
        self.assertRedirects(resp, "/create-team")
        self.assertEqual(len(mail.outbox), 1)
        invite = UnverifiedTeamMember.objects.get(email="inv1@nitdgp.ac.in")

        # Accept invitation
        accept_resp = self.client.get(f"/leader-invitation/{invite.token}")
        self.assertRedirects(accept_resp, "/")
        self.assertFalse(UnverifiedTeamMember.objects.filter(token=invite.token).exists())
        self.assertEqual(
            TeamMember.objects.filter(team=self.leader_team).exclude(email="").count(),
            1,
        )
        self.assertEqual(TeamMember.objects.filter(team=self.leader_team).count(), 3)

        # Render create-team.html and ensure empty slots are NOT readonly
        page = self.client.get("/create-team")
        self.assertEqual(page.status_code, 200)
        html = page.content.decode("utf-8")
        self.assertNotIn("{%", html)
        self.assertIn('id="email-1"', html)
        # Slot 1 has readonly, slot 2 must not
        slot1_block = html.split('id="email-1"')[1].split("/>")[0]
        slot2_block = html.split('id="email-2"')[1].split("/>")[0]
        self.assertIn("readonly", slot1_block)
        self.assertNotIn("readonly", slot2_block)

    def test_join_team_and_accept_invitation(self):
        # Give leader_team at least 1 member so it appears on /join-team
        TeamMember.objects.create(
            team=self.leader_team,
            first_name="Existing",
            last_name="Member",
            email="existing@nitdgp.ac.in",
            phone_no="9000000000",
        )

        self.client.force_login(self.member_user)
        get_resp = self.client.get("/join-team")
        self.assertEqual(get_resp.status_code, 200)
        self.assertContains(get_resp, "AlphaTeam")

        # POST join-team (previously broken by __len__ == 1)
        post_resp = self.client.post(
            "/join-team", {"auth_token": self.leader_team.auth_token}
        )
        self.assertRedirects(post_resp, "/join-team")
        self.assertEqual(len(mail.outbox), 1)
        self.member_team.refresh_from_db()
        self.assertFalse(self.member_team.can_request)

        # Cooldown blocks immediate second request
        mail.outbox.clear()
        post_resp_2 = self.client.post(
            "/join-team", {"auth_token": self.leader_team.auth_token}
        )
        self.assertRedirects(post_resp_2, "/join-team")
        self.assertEqual(len(mail.outbox), 0)

        # Cooldown expires after 24 hours
        self.member_team.can_request_timestamp = timezone.now() - timedelta(hours=25)
        self.member_team.save()
        post_resp_3 = self.client.post(
            "/join-team", {"auth_token": self.leader_team.auth_token}
        )
        self.assertRedirects(post_resp_3, "/join-team")
        self.assertEqual(len(mail.outbox), 1)

        # Leader accepts invitation
        self.client.force_login(self.leader_user)
        accept_resp = self.client.get(
            f"/accept-invitation/{self.member_team.auth_token}"
        )
        self.assertRedirects(accept_resp, "/create-team")
        self.assertTrue(
            TeamMember.objects.filter(
                team=self.leader_team, email=self.member_user.email
            ).exists()
        )

        # Duplicate accept is blocked
        dup_resp = self.client.get(
            f"/accept-invitation/{self.member_team.auth_token}"
        )
        self.assertRedirects(dup_resp, "/create-team")
        self.assertEqual(
            TeamMember.objects.filter(
                team=self.leader_team, email=self.member_user.email
            ).count(),
            1,
        )

    def test_my_team_and_teams_csv(self):
        TeamMember.objects.create(
            team=self.leader_team,
            first_name="Member",
            last_name="One",
            email="member1@nitdgp.ac.in",
            phone_no="9876543211",
        )
        TeamMember.objects.create(
            team=self.leader_team, first_name="", last_name="", email="", phone_no=""
        )

        # my-team renders without TemplateSyntaxError
        self.client.force_login(self.member_user)
        resp = self.client.get("/my-team")
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "AlphaTeam")
        self.assertContains(resp, "Member One")

        # Non-staff cannot download CSV
        csv_denied = self.client.get("/teamsCSV")
        self.assertRedirects(csv_denied, "/")

        # Staff can download CSV without blank placeholder rows
        staff = User.objects.create_user(
            "staff1", "staff1@nitdgp.ac.in", "pass1234", is_staff=True
        )
        self.client.force_login(staff)
        csv_resp = self.client.get("/teamsCSV")
        self.assertEqual(csv_resp.status_code, 200)
        csv_text = csv_resp.content.decode("utf-8")
        self.assertIn("AlphaTeam,Leader One (Leader)", csv_text)
        self.assertIn("AlphaTeam,Member One,member1@nitdgp.ac.in", csv_text)
        self.assertNotIn("AlphaTeam, ,", csv_text)

    def test_password_reset_flow(self):
        resp = self.client.post(
            "/request-password-reset", {"email": "MEMBER1@nitdgp.ac.in"}
        )
        self.assertRedirects(resp, "/reset-token")
        self.assertEqual(len(mail.outbox), 1)

        uidb64 = urlsafe_base64_encode(force_bytes(self.member_user.pk))
        token = default_token_generator.make_token(self.member_user)
        confirm_url = f"/request-password-reset/confirm/{uidb64}/{token}/"
        get_resp = self.client.get(confirm_url)
        self.assertEqual(get_resp.status_code, 200)
        self.assertNotIn("<<<<<<<", get_resp.content.decode("utf-8"))

        post_resp = self.client.post(
            confirm_url, {"password1": "newpass123", "password2": "newpass123"}
        )
        self.assertRedirects(post_resp, "/login")
        self.member_user.refresh_from_db()
        self.assertTrue(self.member_user.check_password("newpass123"))
