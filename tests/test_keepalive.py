from datetime import datetime, timedelta, timezone

from thu_assistant import keepalive as ka
from thu_assistant.gateway_client import CampusError

T0 = datetime(2026, 12, 11, 18, 0, tzinfo=timezone(timedelta(hours=8)))


class ReloginAssistant:
    """info/Learn signed out until a login succeeds; login outcome scripted."""

    def __init__(self, login_error=None, signed_in=False, login_fixes=True):
        self.login_error, self.signed_in, self.login_fixes = login_error, signed_in, login_fixes
        self.logins = 0

    def bridge(self, command, **arguments):
        return {'targets': [{'id': 'info', 'state': 'ALIVE' if self.signed_in else 'LOGIN_REQUIRED'}]}

    def call(self, name, args):
        if name == 'login':
            self.logins += 1
            if self.login_error:
                raise CampusError(self.login_error)
            self.signed_in = self.login_fixes
            return {'status': 'AUTHENTICATED'}
        return {'status': {'authenticated': self.signed_in}}


def relogin_pass(assistant, directory, shown, at=T0):
    return ka.keepalive(assistant, directory=directory, notify=True, relogin=True,
                        notifier=lambda title, message: shown.append(message), clock=lambda: at)


class FakeAssistant:
    def __init__(self, info='ALIVE', learn=True, bridge_error=None, learn_error_code=None):
        self.info, self.learn = info, learn
        self.bridge_error, self.learn_error_code = bridge_error, learn_error_code
        self.bridge_calls = []

    def bridge(self, command, **arguments):
        self.bridge_calls.append(command)
        if self.bridge_error:
            raise CampusError(self.bridge_error)
        return {'status': 'KEEPALIVE_CHECKED', 'targets': [{'id': 'info', 'state': self.info}]}

    def call(self, name, args):
        assert name == 'get_login_status'
        return {'status': {'authenticated': self.learn, 'error_code': self.learn_error_code}}


def states(result):
    return {row['id']: row['state'] for row in result['targets']}


def test_pass_reports_each_site_and_never_claims_course_selection(tmp_path):
    result = ka.keepalive(FakeAssistant(), directory=tmp_path)
    assert states(result) == {'info': 'ALIVE', 'learn': 'ALIVE', 'xk': 'NOT_KEPT'}
    assert ka.load_status(tmp_path)['targets'] == result['targets']


def test_notifies_once_when_a_site_signs_out(tmp_path):
    shown = []
    notifier = lambda title, message: shown.append(message)  # noqa: E731
    ka.keepalive(FakeAssistant(), directory=tmp_path, notify=True, notifier=notifier)
    lost = ka.keepalive(FakeAssistant(learn=False), directory=tmp_path, notify=True, notifier=notifier)
    assert lost['newly_signed_out'] == ['learn'] and len(shown) == 1 and '网络学堂' in shown[0]
    again = ka.keepalive(FakeAssistant(learn=False), directory=tmp_path, notify=True, notifier=notifier)
    assert again['newly_signed_out'] == [] and len(shown) == 1


def test_gateway_failure_still_checks_learn(tmp_path):
    result = ka.keepalive(FakeAssistant(bridge_error='NETWORK_TIMEOUT'), directory=tmp_path)
    assert result['targets'][0] == {'id': 'info', 'state': 'ERROR', 'error': 'NETWORK_TIMEOUT'}
    assert states(result)['learn'] == 'ALIVE'


def test_unreadable_learn_session_is_an_error_not_a_logout(tmp_path):
    result = ka.keepalive(FakeAssistant(learn=False, learn_error_code='STATE_CORRUPT'), directory=tmp_path)
    assert states(result)['learn'] == 'ERROR'
    assert result['newly_signed_out'] == []


def test_relogin_restores_sites_with_one_login_and_no_notification(tmp_path):
    shown, fake = [], ReloginAssistant()
    result = relogin_pass(fake, tmp_path, shown)
    assert fake.logins == 1 and shown == []
    assert states(result)['info'] == 'ALIVE' and states(result)['learn'] == 'ALIVE'
    assert result['relogin']['last']['result'] == 'RESTORED'


def test_relogin_is_off_unless_asked(tmp_path):
    fake = ReloginAssistant()
    ka.keepalive(fake, directory=tmp_path)
    assert fake.logins == 0


def test_two_factor_stops_automatic_logins_until_a_manual_sign_in(tmp_path):
    shown, fake = [], ReloginAssistant(login_error='TWO_FACTOR_REQUIRED')
    first = relogin_pass(fake, tmp_path, shown)
    assert first['relogin']['blocked'] == 'TWO_FACTOR_REQUIRED' and len(shown) == 1
    relogin_pass(fake, tmp_path, shown, T0 + timedelta(minutes=10))
    assert fake.logins == 1 and len(shown) == 1  # no retry, no repeat notice
    fake.signed_in, fake.login_error = True, None  # the user signs in by hand
    assert relogin_pass(fake, tmp_path, shown, T0 + timedelta(minutes=20))['relogin']['blocked'] is None
    fake.signed_in = False
    relogin_pass(fake, tmp_path, shown, T0 + timedelta(minutes=30))
    assert fake.logins == 2  # automatic logins resume after the manual sign-in


def test_transient_failure_retries_next_pass_within_the_daily_limit(tmp_path):
    shown, fake = [], ReloginAssistant(login_error='NETWORK_TIMEOUT')
    for n in range(ka.RELOGIN_DAILY_LIMIT + 3):
        relogin_pass(fake, tmp_path, shown, T0 + timedelta(minutes=10 * n))
    assert fake.logins == ka.RELOGIN_DAILY_LIMIT
    assert len(shown) == 1 and str(ka.RELOGIN_DAILY_LIMIT) in shown[0]
    relogin_pass(fake, tmp_path, shown, T0 + timedelta(hours=25))
    assert fake.logins == ka.RELOGIN_DAILY_LIMIT + 1  # old attempts age out after 24 h


def test_login_that_does_not_bring_sites_back_is_reported(tmp_path):
    shown, fake = [], ReloginAssistant(login_fixes=False)
    result = relogin_pass(fake, tmp_path, shown)
    assert result['relogin']['last']['result'] == 'STILL_SIGNED_OUT' and len(shown) == 1


def test_a_plain_pass_keeps_the_stop_and_the_login_budget(tmp_path):
    shown, fake = [], ReloginAssistant(login_error='BAD_CREDENTIALS')
    before = relogin_pass(fake, tmp_path, shown)['relogin']
    assert ka.keepalive(fake, directory=tmp_path)['relogin'] == before
    relogin_pass(fake, tmp_path, shown, T0 + timedelta(minutes=10))
    assert fake.logins == 1


def test_an_unreachable_network_does_not_lift_the_stop(tmp_path, monkeypatch):
    shown, fake = [], ReloginAssistant(login_error='BAD_CREDENTIALS')
    relogin_pass(fake, tmp_path, shown)

    def offline(*args, **kwargs):
        raise CampusError('NETWORK_TIMEOUT')

    with monkeypatch.context() as patch:
        patch.setattr(fake, 'bridge', offline)
        patch.setattr(fake, 'call', offline)
        during = relogin_pass(fake, tmp_path, shown, T0 + timedelta(minutes=10))
        assert during['relogin']['blocked'] == 'BAD_CREDENTIALS'
    relogin_pass(fake, tmp_path, shown, T0 + timedelta(minutes=20))
    assert fake.logins == 1 and len(shown) == 1


def test_a_login_that_keeps_failing_to_restore_is_notified_once(tmp_path):
    shown, fake = [], ReloginAssistant(login_fixes=False)
    for n in range(3):
        relogin_pass(fake, tmp_path, shown, T0 + timedelta(minutes=10 * n))
    assert fake.logins == 3 and len(shown) == 1
