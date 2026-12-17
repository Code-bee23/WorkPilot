"""Phase 6 tests: Static frontend serving, dashboard sections, and secret safety."""

from fastapi.testclient import TestClient

from backend.config import clear_settings_cache
from backend.main import create_app


def test_frontend_dashboard_and_static_assets_served(monkeypatch, tmp_path):
    """GET / and /static/* should serve the pure HTML/CSS/JS dashboard cleanly."""
    clear_settings_cache()
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{(tmp_path / 'ui_test.db').as_posix()}")
    app = create_app()

    with TestClient(app) as client:
        index_resp = client.get("/")
        assert index_resp.status_code == 200
        assert "text/html" in index_resp.headers["content-type"]
        html = index_resp.text

        for required_label in (
            "WorkPilot",
            "New Conversation",
            "Approval Center",
            "Activity History",
            "Workspace Integrations",
            "Settings",
            "/privacy",
            "/terms",
        ):
            assert required_label in html

        privacy_resp = client.get("/privacy")
        assert privacy_resp.status_code == 200
        assert "WorkPilot Privacy Policy" in privacy_resp.text

        terms_resp = client.get("/terms")
        assert terms_resp.status_code == 200
        assert "WorkPilot Terms of Service" in terms_resp.text

        verify_resp = client.get("/google760e8216881d3738.html")
        assert verify_resp.status_code == 200
        assert verify_resp.text == "google-site-verification: google760e8216881d3738.html"

        css_resp = client.get("/static/css/style.css")
        assert css_resp.status_code == 200
        assert "text/css" in css_resp.headers["content-type"]

        js_resp = client.get("/static/js/app.js")
        assert js_resp.status_code == 200
        js = js_resp.text
        for endpoint in (
            "/api/chat",
            "/api/conversations",
            "/api/approvals",
            "/api/actions",
            "/api/integrations/status",
            "/api/health",
            "/auth/google",
            "/auth/logout",
        ):
            assert endpoint in js

        # Ensure no framework bloat or leaked secrets appear in frontend assets
        combined = html + "\n" + js
        assert "GROQ_API_KEY" not in combined
        assert "GOOGLE_CLIENT_SECRET" not in combined
        assert "gsk_" not in combined
        assert "react" not in html.lower()

    clear_settings_cache()
