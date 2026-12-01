import httpx
import pytest

from checkin import check_in_account, run_check_in_requests
from utils.config import AccountConfig, AppConfig

USER_INFO = ('GET', '/api/user/self')
CHECK_IN_STATUS = ('GET', '/api/user/checkin')
CHECK_IN = ('POST', '/api/user/checkin')
LEGACY_CHECK_IN = ('POST', '/api/user/sign_in')


def status_response(checked_in: bool) -> httpx.Response:
	return httpx.Response(
		200, json={'success': True, 'data': {'enabled': True, 'stats': {'checked_in_today': checked_in}}}
	)


@pytest.fixture
def mock_requests(monkeypatch):
	monkeypatch.delenv('PROVIDERS', raising=False)

	def install(routes):
		requests = []

		def handler(request: httpx.Request) -> httpx.Response:
			requests.append(request)
			route = (request.method, request.url.path)
			if route in routes:
				return routes[route]
			if route == USER_INFO:
				return httpx.Response(200, json={'success': True, 'data': {'quota': 500000, 'used_quota': 0}})
			raise AssertionError(f'Unexpected request: {route}')

		client = httpx.Client(transport=httpx.MockTransport(handler))
		monkeypatch.setattr('checkin.httpx.Client', lambda **kwargs: client)
		return requests

	return install


@pytest.fixture
def run_requests(mock_requests):
	def run(routes, provider_name='anyrouter'):
		provider = AppConfig.load_from_env().providers[provider_name]
		requests = mock_requests(routes)
		account = AccountConfig(cookies=None, api_user='123', provider=provider_name)
		success, before, after = run_check_in_requests({'session': 'test'}, account, 'Test account', provider)

		assert before and before['quota'] == 1.0
		assert after and after['quota'] == 1.0
		for request in requests:
			assert request.headers['new-api-user'] == '123'
			assert request.headers['cookie'] == 'session=test'
		return success, [(request.method, request.url.path) for request in requests]

	return run


def test_anyrouter_posts_after_status_confirms_not_checked_in(run_requests, capsys):
	success, calls = run_requests(
		{
			CHECK_IN_STATUS: status_response(False),
			CHECK_IN: httpx.Response(200, json={'success': True, 'data': {'quota_awarded': 500000}}),
		}
	)

	assert success is True
	assert calls == [USER_INFO, CHECK_IN_STATUS, CHECK_IN, USER_INFO]
	assert 'quota awarded: 500000' in capsys.readouterr().out


def test_anyrouter_skips_post_if_already_checked_in(run_requests):
	success, calls = run_requests({CHECK_IN_STATUS: status_response(True)})

	assert success is True
	assert calls == [USER_INFO, CHECK_IN_STATUS, USER_INFO]


@pytest.mark.parametrize('status_code', [404, 405])
def test_anyrouter_falls_back_if_status_endpoint_is_unavailable(run_requests, status_code):
	success, calls = run_requests(
		{CHECK_IN_STATUS: httpx.Response(status_code), LEGACY_CHECK_IN: httpx.Response(200, json={'ret': 1})}
	)

	assert success is True
	assert calls == [USER_INFO, CHECK_IN_STATUS, LEGACY_CHECK_IN, USER_INFO]


@pytest.mark.parametrize(
	'response',
	[
		pytest.param(httpx.Response(401), id='authentication-failed'),
		pytest.param(httpx.Response(403), id='forbidden'),
		pytest.param(httpx.Response(500), id='server-error'),
		pytest.param(
			httpx.Response(200, json={'success': False, 'message': 'Check-in feature is not enabled'}), id='disabled'
		),
		pytest.param(httpx.Response(200, json={'success': True, 'data': {'stats': {}}}), id='missing-status'),
		pytest.param(httpx.Response(200, text='<html>success</html>'), id='not-json'),
	],
)
def test_anyrouter_does_not_post_when_status_is_unknown(run_requests, response):
	success, calls = run_requests({CHECK_IN_STATUS: response})

	assert success is False
	assert calls == [USER_INFO, CHECK_IN_STATUS, USER_INFO]


@pytest.mark.parametrize(
	('response', 'expected'),
	[
		pytest.param(
			httpx.Response(200, json={'success': False, 'message': 'Already checked in today'}), True, id='duplicate'
		),
		pytest.param(
			httpx.Response(200, json={'success': False, 'message': 'Turnstile token is empty'}), False, id='turnstile'
		),
		pytest.param(httpx.Response(200, json={'success': False, 'code': 0}), False, id='legacy-success-code'),
		pytest.param(httpx.Response(200, text='<html>success</html>'), False, id='not-json'),
		pytest.param(httpx.Response(404), False, id='post-unavailable'),
	],
)
def test_anyrouter_handles_new_api_post_result_without_retry(run_requests, response, expected):
	success, calls = run_requests({CHECK_IN_STATUS: status_response(False), CHECK_IN: response})

	assert success is expected
	assert calls == [USER_INFO, CHECK_IN_STATUS, CHECK_IN, USER_INFO]


def test_anyrouter_explicit_legacy_path_skips_status_probe(run_requests, monkeypatch):
	monkeypatch.setenv(
		'PROVIDERS', '{"anyrouter":{"domain":"https://anyrouter.top","sign_in_path":"/api/user/sign_in"}}'
	)
	success, calls = run_requests({LEGACY_CHECK_IN: httpx.Response(200, json={'ret': 1})})

	assert success is True
	assert calls == [USER_INFO, LEGACY_CHECK_IN, USER_INFO]


def test_agentrouter_still_checks_in_without_a_post(run_requests):
	success, calls = run_requests({}, 'agentrouter')

	assert success is True
	assert calls == [USER_INFO, USER_INFO]


async def test_access_token_uses_bearer_and_waf_cookies_without_browser_login(mock_requests, mocker):
	requests = mock_requests(
		{CHECK_IN_STATUS: status_response(False), CHECK_IN: httpx.Response(200, json={'success': True})}
	)
	get_waf = mocker.patch('checkin.get_waf_cookies_with_browser', return_value={'acw_tc': 'waf-cookie'})
	login = mocker.patch('checkin.login_with_credentials')
	account = AccountConfig(cookies={'session': 'old-session'}, api_user='123', access_token='nap_test')
	app_config = AppConfig.load_from_env()

	success, _, _ = await check_in_account(account, 0, app_config)

	assert success is True
	assert [(request.method, request.url.path) for request in requests] == [
		USER_INFO,
		CHECK_IN_STATUS,
		CHECK_IN,
		USER_INFO,
	]
	get_waf.assert_awaited_once()
	login.assert_not_awaited()
	for request in requests:
		assert request.headers['authorization'] == 'Bearer nap_test'
		assert request.headers['cookie'] == 'acw_tc=waf-cookie'
		assert 'new-api-user' not in request.headers


async def test_access_token_without_waf_cookies_does_not_fall_back_to_legacy(mock_requests):
	requests = mock_requests({CHECK_IN_STATUS: httpx.Response(404)})
	app_config = AppConfig.load_from_env()
	app_config.providers['anyrouter'].bypass_method = None
	account = AccountConfig(cookies=None, access_token='nap_test')

	success, _, _ = await check_in_account(account, 0, app_config)

	assert success is False
	assert [(request.method, request.url.path) for request in requests] == [USER_INFO, CHECK_IN_STATUS, USER_INFO]
	assert all('cookie' not in request.headers for request in requests)


@pytest.mark.parametrize(
	('response', 'expected'),
	[
		pytest.param(httpx.Response(401, text='Unauthorized'), 'HTTP 401', id='non-json'),
		pytest.param(
			httpx.Response(401, json={'success': False, 'code': 'AUTH_UNAUTHORIZED'}),
			'AUTH_UNAUTHORIZED',
			id='api-error',
		),
	],
)
def test_user_info_401_stops_before_check_in(mock_requests, response, expected):
	requests = mock_requests({USER_INFO: response})
	provider = AppConfig.load_from_env().providers['anyrouter']
	account = AccountConfig(cookies=None, api_user='123')

	success, before, after = run_check_in_requests({'session': 'test'}, account, 'Test account', provider)

	assert success is False
	assert before and expected in before['error']
	assert after is None
	assert [(request.method, request.url.path) for request in requests] == [USER_INFO]
