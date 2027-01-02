"""Concurrent read-only result polling must fit within its own rate limit."""
from flask import Flask
from app.api import routes
from app.extensions import limiter
from app.services import background_requests


class FakeRedis(dict):
    def set(self, key, value, xx=False, **_kwargs):
        if not xx or key in self:
            self[key] = value


def test_progress_is_added_only_to_a_task_that_is_still_running(monkeypatch):
    import json
    app = Flask(__name__)
    conn = FakeRedis(k=json.dumps({"state": "running", "owner": "o"}))
    monkeypatch.setitem(background_requests._live_tasks, "t", (conn, "k", "mycomap_blast"))
    with app.app_context():
        from flask import g
        background_requests.report_progress({"queue_position": 2})  # not a background task
        assert "progress" not in json.loads(conn["k"])
        g.background_task_id = "t"
        background_requests.report_progress({"queue_position": 2})
        assert json.loads(conn["k"]) == {"state": "running", "owner": "o",
                                         "progress": {"queue_position": 2}}
        del conn["k"]
        background_requests.report_progress({"queue_position": 1})
        assert "k" not in conn


def test_six_concurrent_previews_fit_but_polling_stays_bounded(monkeypatch):
    app = Flask(__name__)
    app.config.update(SECRET_KEY='test', RATELIMIT_STORAGE_URI='memory://', RATELIMIT_ENABLED=True)
    limiter.init_app(app)
    app.register_blueprint(routes.bp, url_prefix='/api')
    monkeypatch.setattr(background_requests, 'fetch', lambda _id: {'state': 'running'})
    client = app.test_client()
    for n in range(600):
        response = client.get(f'/api/background/task{n % 6}', environ_overrides={'REMOTE_ADDR': '192.0.2.245'})
        assert response.status_code == 202
    assert client.get('/api/background/task0', environ_overrides={'REMOTE_ADDR': '192.0.2.245'}).status_code == 429
