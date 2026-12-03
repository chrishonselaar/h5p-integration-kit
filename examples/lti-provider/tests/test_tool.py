"""
Tool checks without an LMS: tenant isolation, teacher-only pages, editor tickets, scores.

    pip install pytest
    pytest tests                                                     # SQLite (temporary file)
    DATABASE_URL=postgresql+psycopg://user:pw@localhost/db pytest tests   # PostgreSQL

Two platforms (LMSes) each get a teacher launch and a student launch; the launches are put in the
test client's session as if the LMS had launched them.
"""

import base64
from datetime import datetime
import hashlib
import hmac
import json
import os
import sys
import tempfile
from urllib.parse import parse_qs, urlparse

import pytest

if 'DATABASE_URL' not in os.environ:
    os.environ['DATABASE_URL'] = 'sqlite:///' + os.path.join(tempfile.mkdtemp(), 'test.db')
os.environ['H5P_TOOL_SECRET'] = 'test-secret'
os.environ['SECRET_KEY'] = 'test-key'
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import app as tool  # noqa: E402
import store  # noqa: E402

DEEP_LINK = {'https://purl.imsglobal.org/spec/lti/claim/message_type': 'LtiDeepLinkingRequest',
             'https://purl.imsglobal.org/spec/lti-dl/claim/deep_linking_settings': {
                 'deep_link_return_url': 'https://lms.example/return'}}


@pytest.fixture(scope='module')
def world():
    store.metadata.drop_all(store.engine)
    store.init_db()
    a = store.save_platform('https://lms-a.example', 'client-a', 'https://lms-a.example/auth',
                            'https://lms-a.example/token', 'https://lms-a.example/jwks', ['1'])
    b = store.save_platform('https://lms-b.example', 'client-b', 'https://lms-b.example/auth',
                            'https://lms-b.example/token', 'https://lms-b.example/jwks', ['1'])
    launches = {}
    for name, platform, instructor, content in [('teacher_a', a, 1, None), ('student_a', a, 0, 'c-a'),
                                                ('teacher_b', b, 1, None), ('student_b', b, 0, 'c-b')]:
        launch_id = f'lti1p3-launch-{name}'
        store.save_launch(launch_id=launch_id, platform_id=platform, deployment_id='1', user_id=name,
                          resource_link_id=f'rl-{name}', h5p_content_id=content, is_instructor=instructor,
                          ags_claim=None)
        issuer = store.get_platform(platform)['issuer']
        store.DbCache().set(launch_id, {'iss': issuer, 'aud': store.get_platform(platform)['client_id'],
                                        **(DEEP_LINK if instructor else {})})
        launches[name] = launch_id
    store.claim_content('c-a', a, 'Quiz of A', 'teacher_a')
    store.claim_content('c-b', b, 'Quiz of B', 'teacher_b')
    return {'a': a, 'b': b, **launches}


def client_for(*launch_ids):
    client = tool.app.test_client()
    with client.session_transaction() as s:
        s['launches'] = list(launch_ids)
    return client


def test_picker_shows_only_own_content(world):
    page = client_for(world['teacher_a']).get(f"/lti/picker?launch={world['teacher_a']}").get_data(as_text=True)
    assert 'Quiz of A' in page and 'Quiz of B' not in page


def test_picker_without_deep_linking_links_content_to_the_activity(world):
    # An LMS without Deep Linking: "Use this" links the content to this activity in the tool; the
    # custom parameter line stays available for LMSes that copy activities into courses.
    launch_id = 'lti1p3-launch-teacher_a_plain'
    store.save_launch(launch_id=launch_id, platform_id=world['a'], deployment_id='1', user_id='teacher_a',
                      resource_link_id='rl-plain', h5p_content_id=None, is_instructor=1, ags_claim=None)
    platform = store.get_platform(world['a'])
    store.DbCache().set(launch_id, {'iss': platform['issuer'], 'aud': platform['client_id']})
    page = client_for(launch_id).get(f'/lti/picker?launch={launch_id}').get_data(as_text=True)
    assert 'h5p_content_id=c-a' in page and 'c-b' not in page
    assert 'action="/lti/activity-content"' in page and 'action="/lti/deep-link"' not in page


def test_launch_not_in_session_is_refused(world):
    assert client_for(world['teacher_a']).get(f"/lti/picker?launch={world['teacher_b']}").status_code == 403


def test_students_cannot_pick_or_edit(world):
    c = client_for(world['student_a'])
    assert c.get(f"/lti/picker?launch={world['student_a']}").status_code == 403
    assert c.get(f"/lti/editor?launch={world['student_a']}").status_code == 403


def test_edit_other_platforms_content_refused(world):
    c = client_for(world['teacher_a'])
    assert c.get(f"/lti/editor?launch={world['teacher_a']}&content=c-b").status_code == 403
    assert c.get(f"/lti/preview/c-b?launch={world['teacher_a']}").status_code == 403


def test_deep_link_other_platforms_content_refused(world):
    c = client_for(world['teacher_a'])
    response = c.post('/lti/deep-link', data={'launch': world['teacher_a'], 'content_id': 'c-b',
                                              'csrf': tool.sign('picker', world['teacher_a'])})
    assert response.status_code == 403


def test_deep_link_needs_csrf(world):
    c = client_for(world['teacher_a'])
    response = c.post('/lti/deep-link', data={'launch': world['teacher_a'], 'content_id': 'c-a', 'csrf': 'x'})
    assert response.status_code == 403


def editor_ticket(world, content=None):
    c = client_for(world['teacher_a'])
    url = f"/lti/editor?launch={world['teacher_a']}" + (f'&content={content}' if content else '')
    location = c.get(url).headers['Location']
    ticket = parse_qs(urlparse(location).query)['ticket'][0]
    payload, sig = ticket.split('.')
    expected = base64.urlsafe_b64encode(hmac.new(b'test-secret', f'h5p-editor-ticket.{payload}'.encode(),
                                                 hashlib.sha256).digest()).rstrip(b'=').decode()
    return c, json.loads(base64.urlsafe_b64decode(payload + '=' * (-len(payload) % 4))), sig == expected


def test_editor_ticket_is_signed_and_scoped(world):
    _, new, valid = editor_ticket(world)
    assert valid and new['scope'] == 'new' and new['contentId'] is None
    _, edit, valid = editor_ticket(world, 'c-a')
    assert valid and edit['scope'] == 'edit' and edit['contentId'] == 'c-a'


def test_editor_ticket_carries_the_organisation_when_set(world, monkeypatch):
    _, plain, _ = editor_ticket(world)
    assert 'org' not in plain
    monkeypatch.setattr(tool, 'H5P_ORG', 'team-a')
    _, with_org, valid = editor_ticket(world)
    assert valid and with_org['org'] == 'team-a'


def play_pass(html):
    """The pass in the player iframe: (payload, valid signature)."""
    import re
    src = re.search(r'<iframe src="([^"]+)"', html).group(1).replace('&amp;', '&')
    passes = parse_qs(urlparse(src).query).get('pass')
    if not passes:
        return None, False
    payload, sig = passes[0].split('.')
    expected = base64.urlsafe_b64encode(hmac.new(b'test-secret', f'h5p-play-pass.{payload}'.encode(),
                                                 hashlib.sha256).digest()).rstrip(b'=').decode()
    return json.loads(base64.urlsafe_b64decode(payload + '=' * (-len(payload) % 4))), hmac.compare_digest(sig, expected)


def test_player_carries_a_play_pass_for_its_content(world):
    html = client_for(world['teacher_a']).get(f"/lti/preview/c-a?launch={world['teacher_a']}").get_data(as_text=True)
    p, valid = play_pass(html)
    assert valid and p['contentId'] == 'c-a' and 0 < p['exp'] - tool.time.time() <= 24 * 3600


def player_for(launch_id, content_id, teacher_can_edit):
    with tool.app.test_request_context():
        return tool.render_player(launch_id, content_id, teacher_can_edit=teacher_can_edit)


def test_teacher_player_has_edit_button_for_own_content(world):
    html = player_for(world['teacher_a'], 'c-a', True)
    assert 'Edit this content' in html and f"/lti/editor?launch={world['teacher_a']}&amp;content=c-a" in html
    # the button leads to the editor, which still checks the launch and the owner itself
    r = client_for(world['teacher_a']).get(f"/lti/editor?launch={world['teacher_a']}&content=c-a")
    assert r.status_code in (302, 303)
    assert client_for(world['teacher_a']).get(f"/lti/editor?launch={world['teacher_a']}&content=c-b").status_code == 403


def test_student_player_has_no_edit_button(world):
    html = player_for(world['student_a'], 'c-a', False)
    assert 'Edit this content' not in html and 'h5pSaved' not in html


def test_player_without_secret_has_no_pass(world, monkeypatch):
    monkeypatch.setattr(tool, 'H5P_TOOL_SECRET', '')
    html = client_for(world['teacher_a']).get(f"/lti/preview/c-a?launch={world['teacher_a']}").get_data(as_text=True)
    assert play_pass(html) == (None, False) and '/play/c-a"' in html


def test_editor_done_needs_h5p_server_signature(world):
    c, ticket, _ = editor_ticket(world)
    done = f"/lti/editor/done?launch={world['teacher_a']}&ticket={ticket['jti']}&contentId=c-new&title=New"
    assert c.get(done + '&sig=forged').status_code == 403
    sig = tool.tool_signature(f"h5p-editor-saved.{ticket['jti']}.c-new")
    assert c.get(done + f'&sig={sig}').status_code == 200
    assert store.content_owner('c-new') == world['a']


def test_editor_done_cannot_claim_other_platforms_content(world):
    c, ticket, _ = editor_ticket(world)
    sig = tool.tool_signature(f"h5p-editor-saved.{ticket['jti']}.c-b")
    done = f"/lti/editor/done?launch={world['teacher_a']}&ticket={ticket['jti']}&contentId=c-b&title=Mine&sig={sig}"
    assert c.get(done).status_code == 403
    assert store.content_owner('c-b') == world['b']


def score(client, launch_id, content_id, raw=1, maximum=1, token=None, parent=False):
    statement = {'result': {'score': {'raw': raw, 'max': maximum}}}
    if parent:
        statement['context'] = {'contextActivities': {'parent': [{'id': 'x'}]}}
    return client.post('/lti/score', json={'launch_id': launch_id, 'contentId': content_id, 'statement': statement},
                       headers={'X-CSRF-Token': token if token is not None else tool.sign('score', launch_id)})


def test_score_is_stored_for_own_launch(world):
    response = score(client_for(world['student_a']), world['student_a'], 'c-a')
    assert response.status_code == 200 and response.get_json()['status'] == 'stored'


def test_score_for_another_session_refused(world):
    assert score(client_for(world['student_a']), world['student_b'], 'c-b').status_code == 403


def test_score_needs_token(world):
    assert score(client_for(world['student_a']), world['student_a'], 'c-a', token='x').status_code == 403


def test_score_ignores_other_content_and_sub_questions(world):
    c = client_for(world['student_a'])
    assert score(c, world['student_a'], 'c-b').get_json()['status'] == 'ignored'
    assert score(c, world['student_a'], 'c-a', parent=True).get_json()['status'] == 'ignored'
    assert score(c, world['student_a'], 'c-a', raw=5, maximum=1).status_code == 400


def test_jwks_has_the_public_key(world):
    keys = tool.app.test_client().get('/.well-known/jwks.json').get_json()['keys']
    assert len(keys) == 1 and keys[0]['kty'] == 'RSA'


def test_registration_key_required_when_set(world, monkeypatch):
    monkeypatch.setattr(tool, 'LTI_REGISTRATION_KEY', 'secret-key')
    c = tool.app.test_client()
    assert c.get('/lti/register?openid_configuration=https://x.example/c').status_code == 403
    assert c.get('/lti/register?key=secret-key').status_code == 200


def test_purge_keeps_recent_launches(world):
    before = store.get_launch(world['student_a'])
    assert store.purge_older_than(1) == (0, 0)
    assert store.get_launch(world['student_a']) == before
    deleted_launches, _ = store.purge_older_than(-1)   # everything is "older" than tomorrow
    assert deleted_launches >= 4 and store.get_launch(world['student_a']) is None


# --- Content per activity, for LMSes without Deep Linking --------------------------

RL = 'https://purl.imsglobal.org/spec/lti/claim/'


def activity_launch(world, name, platform, instructor, resource_link, custom=None):
    """A resource link launch (no Deep Linking) from activity `resource_link`, without content yet."""
    launch_id = f'lti1p3-launch-{name}'
    store.save_launch(launch_id=launch_id, platform_id=world[platform], deployment_id='1', user_id=name,
                      resource_link_id=resource_link, h5p_content_id=custom, is_instructor=instructor, ags_claim=None)
    p = store.get_platform(world[platform])
    store.DbCache().set(launch_id, {'iss': p['issuer'], 'aud': p['client_id'],
                                    RL + 'resource_link': {'id': resource_link}, RL + 'deployment_id': '1',
                                    **({RL + 'custom': {'h5p_content_id': custom}} if custom else {})})
    return launch_id


def use(client, launch_id, content_id, csrf=None):
    return client.post('/lti/activity-content', data={'launch': launch_id, 'content_id': content_id,
                                                      'csrf': csrf or tool.sign('picker', launch_id)})


def test_teacher_chooses_content_for_an_activity(world):
    t = activity_launch(world, 'act-teacher', 'a', 1, 'act-1')
    c = client_for(t)
    page = c.get(f'/lti/picker?launch={t}').get_data(as_text=True)
    assert 'action="/lti/activity-content"' in page and 'Quiz of A' in page and 'Quiz of B' not in page
    r = use(c, t, 'c-a')
    assert r.status_code == 302 and r.headers['Location'].endswith(f'/lti/activity?launch={t}')
    assert store.activity_content(world['a'], '1', 'act-1') == 'c-a'
    player = c.get(f'/lti/activity?launch={t}').get_data(as_text=True)
    assert '/play/c-a' in player and 'Edit this content' in player and 'Choose other content' in player
    # the teacher's own launch now scores for that content
    assert store.get_launch(t)['h5p_content_id'] == 'c-a'


def test_later_launches_of_the_activity_get_its_content(world):
    store.set_activity_content(world['a'], '1', 'act-2', 'c-a', 'teacher')
    data = {RL + 'resource_link': {'id': 'act-2'}, RL + 'deployment_id': '1'}
    assert tool.content_for_launch(data, world['a']) == 'c-a'
    # the same activity id in another LMS or deployment is another activity
    assert tool.content_for_launch(data, world['b']) == ''
    assert tool.content_for_launch({**data, RL + 'deployment_id': '2'}, world['a']) == ''
    # a custom parameter always wins
    assert tool.content_for_launch({**data, RL + 'custom': {'h5p_content_id': 'c-x'}}, world['a']) == 'c-x'


def test_choosing_for_an_activity_is_guarded(world):
    t = activity_launch(world, 'act-teacher-3', 'a', 1, 'act-3')
    c = client_for(t)
    assert use(c, t, 'c-b').status_code == 403                 # another LMS's content
    assert use(c, t, 'unknown').status_code == 403             # content no LMS owns
    assert use(c, t, 'c-a', csrf='x').status_code == 403       # no valid form token
    s = activity_launch(world, 'act-student-3', 'a', 0, 'act-3')
    assert use(client_for(s), s, 'c-a').status_code == 403     # students
    assert store.activity_content(world['a'], '1', 'act-3') is None


def test_custom_parameter_activity_offers_no_choice(world):
    t = activity_launch(world, 'act-teacher-4', 'a', 1, 'act-4', custom='c-a')
    c = client_for(t)
    assert use(c, t, 'c-a').status_code == 400
    player = c.get(f'/lti/activity?launch={t}').get_data(as_text=True)
    assert 'Edit this content' in player and 'Choose other content' not in player


def test_student_without_content_waits(world):
    s = activity_launch(world, 'act-student-5', 'a', 0, 'act-5')
    page = client_for(s).get(f'/lti/activity?launch={s}').get_data(as_text=True)
    assert 'Not ready yet' in page and 'Choose other content' not in page


def test_designers_count_as_teachers():
    roles = RL + 'roles'
    lis = 'http://purl.imsglobal.org/vocab/lis/v2/'
    assert tool.is_teacher({roles: [lis + 'membership#ContentDeveloper']})
    assert tool.is_teacher({roles: [lis + 'membership#Instructor']})
    assert tool.is_teacher({roles: [lis + 'institution/person#Staff']})
    assert not tool.is_teacher({roles: [lis + 'membership#Learner']})


# --- Self-service registration for LMSes without Dynamic Registration ----------------

class FakeResponse:
    def __init__(self, data):
        self.data = data

    def json(self):
        return self.data

    def raise_for_status(self):
        pass


MANUAL = {'issuer': 'https://lms-c.example', 'client_id': 'client-c', 'deployment_id': 'dep-1',
          'auth_login_url': 'https://lms-c.example/auth', 'auth_token_url': 'https://lms-c.example/token',
          'key_set_url': 'https://lms-c.example/jwks'}


@pytest.fixture
def registration(monkeypatch):
    monkeypatch.setattr(tool, 'LTI_REGISTRATION_KEY', 'reg-key')
    monkeypatch.setattr(tool, 'APP_URL', 'https://tool.example')
    fetched = []
    def fake_get(url, timeout=None):
        fetched.append(url)
        return FakeResponse({'keys': [{'kty': 'RSA', 'kid': 'k1'}]} if url.endswith('/jwks') else {'error': 'nope'})
    monkeypatch.setattr(tool.requests, 'get', fake_get)
    return fetched


def test_registration_page_shows_addresses_and_form(world, registration):
    c = tool.app.test_client()
    assert c.get('/lti/register').status_code == 403
    page = c.get('/lti/register?key=reg-key').get_data(as_text=True)
    assert 'https://tool.example/lti/login' in page and 'https://tool.example/.well-known/jwks.json' in page
    assert 'name="auth_token_url"' in page and 'https://tool.example/lti/register?key=reg-key' in page


def test_registration_page_title_and_intro_can_be_set(world, registration, monkeypatch):
    monkeypatch.setattr(tool, 'LTI_REGISTER_TITLE', 'Connect aNewSpring to the Example test environment')
    monkeypatch.setattr(tool, 'LTI_REGISTER_INTRO', 'For the <b>admin</b> of Example.')
    page = tool.app.test_client().get('/lti/register?key=reg-key').get_data(as_text=True)
    assert '<h1>Connect aNewSpring to the Example test environment</h1>' in page
    assert 'For the &lt;b&gt;admin&lt;/b&gt; of Example.' in page   # plain text, escaped


def test_lms_registers_itself_by_form(world, registration):
    c = tool.app.test_client()
    assert c.post('/lti/register', data={**MANUAL, 'key': 'wrong'}).status_code == 403
    r = c.post('/lti/register', data={**MANUAL, 'key': 'reg-key'})
    assert r.status_code == 200 and 'is connected' in r.get_data(as_text=True)
    p = store.find_platform('https://lms-c.example', 'client-c')
    assert p and p['key_set_url'] == 'https://lms-c.example/jwks' and json.loads(p['deployment_ids']) == ['dep-1']
    # the same LMS again may not overwrite it (e.g. another key set)
    again = c.post('/lti/register', data={**MANUAL, 'key': 'reg-key', 'key_set_url': 'https://evil.example/jwks'})
    assert again.status_code == 400 and 'already connected' in again.get_data(as_text=True)
    assert store.find_platform('https://lms-c.example', 'client-c')['key_set_url'] == 'https://lms-c.example/jwks'


def test_registration_form_checks_its_values(world, registration):
    c = tool.app.test_client()
    page = c.post('/lti/register', data={**MANUAL, 'key': 'reg-key', 'client_id': 'client-d', 'deployment_id': '',
                                         'auth_token_url': 'http://lms-c.example/token'}).get_data(as_text=True)
    assert 'Deployment ID is empty' in page and 'Access Token URL must be a web address' in page
    assert 'value="client-d"' in page   # what was typed stays in the form
    bad_keys = c.post('/lti/register', data={**MANUAL, 'key': 'reg-key', 'client_id': 'client-e',
                                             'key_set_url': 'https://lms-c.example/not-keys'})
    assert bad_keys.status_code == 400 and 'Public Keyset URL does not return' in bad_keys.get_data(as_text=True)
    assert not store.find_platform('https://lms-c.example', 'client-d')
    assert not store.find_platform('https://lms-c.example', 'client-e')


def test_assign_content_keeps_the_date_the_content_was_made(world, monkeypatch):
    monkeypatch.setattr(tool.requests, 'get', lambda url, headers=None, timeout=None: FakeResponse(
        {'title': 'Old lesson', 'created': '2026-10-26T14:38:36.886Z'}))
    runner = tool.app.test_cli_runner()
    assert runner.invoke(args=['assign-content', 'old-1', '1']).exit_code == 0
    [row] = [c for c in store.platform_contents(1) if c['content_id'] == 'old-1']
    assert row['created_at'] == datetime(2026, 10, 26, 14, 38, 36, 886000)
    # Run again for content the platform already has: title and date are refreshed, the owner stays
    monkeypatch.setattr(tool.requests, 'get', lambda url, headers=None, timeout=None: FakeResponse(
        {'title': 'Old lesson, renamed', 'created': '2026-10-25T09:00:00+02:00'}))
    assert runner.invoke(args=['assign-content', 'old-1', '1']).exit_code == 0
    [row] = [c for c in store.platform_contents(1) if c['content_id'] == 'old-1']
    assert (row['title'], row['created_at']) == ('Old lesson, renamed', datetime(2026, 10, 25, 7, 0))
    assert runner.invoke(args=['assign-content', 'old-1', '2']).exit_code != 0   # another platform: refused


# --- Organisations: an LMS that registers with the key shares the organisation's content ----------------------------

ORG_CONTENT = [   # what the H5P server's /api/content?org=umcg returns (the tool filters on org again)
    {'id': 'u-1', 'title': 'Lesson one', 'org': 'umcg', 'created': '2026-10-26T14:38:36.886Z'},
    {'id': 'u-2', 'title': 'Lesson two', 'org': 'umcg', 'created': None},
    {'id': 'x-1', 'title': 'Not theirs', 'org': 'other', 'created': None},
]


@pytest.fixture
def org_registration(monkeypatch):
    """Registration with the key joins organisation umcg; the H5P server lists ORG_CONTENT."""
    monkeypatch.setattr(tool, 'LTI_REGISTRATION_KEY', 'reg-key')
    monkeypatch.setattr(tool, 'LTI_REGISTRATION_ORG', 'umcg')
    monkeypatch.setattr(tool, 'APP_URL', 'https://tool.example')
    monkeypatch.setattr(tool, 'H5P_SERVER', 'https://h5p.example')
    calls = []

    def fake_get(url, params=None, headers=None, timeout=None):
        calls.append((url, params))
        if url == 'https://h5p.example/api/content':
            return FakeResponse({'content': ORG_CONTENT})
        if url.endswith('/jwks'):
            return FakeResponse({'keys': [{'kty': 'RSA', 'kid': 'k1'}]})
        if url.endswith('/openid-configuration'):
            return FakeResponse({'issuer': 'https://moodle-org.example', 'registration_endpoint': 'https://moodle-org.example/reg',
                                 'authorization_endpoint': 'https://moodle-org.example/auth',
                                 'token_endpoint': 'https://moodle-org.example/token',
                                 'jwks_uri': 'https://moodle-org.example/jwks'})
        raise AssertionError(url)
    monkeypatch.setattr(tool.requests, 'get', fake_get)
    return calls


def org_teacher_launch(platform_id, name):
    launch_id = f'lti1p3-launch-{name}'
    store.save_launch(launch_id=launch_id, platform_id=platform_id, deployment_id='1', user_id=name,
                      resource_link_id=f'rl-{name}', h5p_content_id=None, is_instructor=1, ags_claim=None)
    platform = store.get_platform(platform_id)
    store.DbCache().set(launch_id, {'iss': platform['issuer'], 'aud': platform['client_id'], **DEEP_LINK})
    return launch_id


def test_lms_registered_with_the_key_shares_the_organisations_content(world, org_registration):
    # u-1 was already given to platform A (e.g. the provider's own test LMS) before organisations existed
    store.claim_content('u-1', world['a'], 'Lesson one', 'admin')
    c = tool.app.test_client()
    r = c.post('/lti/register', data={**MANUAL, 'key': 'reg-key', 'issuer': 'https://lms-org.example',
                                      'client_id': 'org-1'})
    assert r.status_code == 200
    assert ('https://h5p.example/api/content', {'org': 'umcg'}) in org_registration
    p = store.find_platform('https://lms-org.example', 'org-1')
    assert p['org'] == 'umcg'
    ids = {row['content_id'] for row in store.platform_contents(p['id'])}
    assert ids == {'u-1', 'u-2'}   # the organisation's content only, also what another platform had
    assert store.content_owner('u-1') == world['a']   # the first owner keeps it
    [u1] = [row for row in store.platform_contents(p['id']) if row['content_id'] == 'u-1']
    assert u1['org'] == 'umcg'
    [u2] = [row for row in store.platform_contents(p['id']) if row['content_id'] == 'u-2']
    assert u2['created_at'] is not None
    assert 'u-1' in {row['content_id'] for row in store.platform_contents(world['a'])}   # A still has it
    assert not {'u-1', 'u-2'} & {row['content_id'] for row in store.platform_contents(world['b'])}

    # Its teacher sees the lessons in the picker and may edit them; saving does not move the owner
    launch_id = org_teacher_launch(p['id'], 'teacher_org')
    teacher = client_for(launch_id)
    page = teacher.get(f'/lti/picker?launch={launch_id}').get_data(as_text=True)
    assert 'Lesson one' in page and 'Lesson two' in page and 'Not theirs' not in page and 'Quiz of A' not in page
    assert teacher.get(f'/lti/editor?launch={launch_id}&content=u-1').status_code == 302
    assert teacher.get(f'/lti/editor?launch={launch_id}&content=c-a').status_code == 403   # A's own content
    location = teacher.get(f'/lti/editor?launch={launch_id}&content=u-1').headers['Location']
    jti = json.loads(base64.urlsafe_b64decode(parse_qs(urlparse(location).query)['ticket'][0].split('.')[0] + '==='))['jti']
    sig = tool.tool_signature(f'h5p-editor-saved.{jti}.u-1')
    done = teacher.get(f'/lti/editor/done?launch={launch_id}&ticket={jti}&contentId=u-1&title=Lesson+one+v2&sig={sig}')
    assert done.status_code == 200 and store.content_owner('u-1') == world['a']
    # Content its teacher makes belongs to the organisation too
    location = teacher.get(f'/lti/editor?launch={launch_id}').headers['Location']
    jti = json.loads(base64.urlsafe_b64decode(parse_qs(urlparse(location).query)['ticket'][0].split('.')[0] + '==='))['jti']
    sig = tool.tool_signature(f'h5p-editor-saved.{jti}.u-new')
    assert teacher.get(f'/lti/editor/done?launch={launch_id}&ticket={jti}&contentId=u-new&title=New&sig={sig}').status_code == 200

    # A second LMS with the same key: it shares everything, the first loses nothing
    r = c.post('/lti/register', data={**MANUAL, 'key': 'reg-key', 'issuer': 'https://lms-org2.example',
                                      'client_id': 'org-2'})
    assert r.status_code == 200
    second = store.find_platform('https://lms-org2.example', 'org-2')
    assert {row['content_id'] for row in store.platform_contents(second['id'])} == {'u-1', 'u-2', 'u-new'}
    assert {row['content_id'] for row in store.platform_contents(p['id'])} == {'u-1', 'u-2', 'u-new'}


def test_lms_registered_by_dynamic_registration_joins_the_organisation(world, org_registration, monkeypatch):
    monkeypatch.setattr(tool.requests, 'post', lambda url, json=None, headers=None, timeout=None: type(
        'R', (), {'status_code': 200, 'json': lambda self: {'client_id': 'moodle-org-1', 'https://purl.imsglobal.org/'
                  'spec/lti-tool-configuration': {'deployment_id': '7'}}})())
    r = tool.app.test_client().get('/lti/register?key=reg-key&openid_configuration='
                                   'https://moodle-org.example/.well-known/openid-configuration&registration_token=t')
    assert r.status_code == 200
    p = store.find_platform('https://moodle-org.example', 'moodle-org-1')
    assert p['org'] == 'umcg' and {'u-1', 'u-2'} <= {row['content_id'] for row in store.platform_contents(p['id'])}


def test_registration_without_organisation_shares_nothing(world, registration):
    c = tool.app.test_client()
    assert c.post('/lti/register', data={**MANUAL, 'key': 'reg-key', 'issuer': 'https://lms-plain.example',
                                         'client_id': 'plain-1'}).status_code == 200
    p = store.find_platform('https://lms-plain.example', 'plain-1')
    assert p['org'] is None and store.platform_contents(p['id']) == []


def test_registration_succeeds_when_the_h5p_server_is_down(world, org_registration, monkeypatch):
    real_get = tool.requests.get

    def down(url, **kwargs):
        if url.endswith('/api/content'):
            raise tool.requests.ConnectionError('down')
        return real_get(url, **kwargs)
    monkeypatch.setattr(tool.requests, 'get', down)
    r = tool.app.test_client().post('/lti/register', data={**MANUAL, 'key': 'reg-key', 'issuer': 'https://lms-down.example',
                                                           'client_id': 'down-1'})
    assert r.status_code == 200
    p = store.find_platform('https://lms-down.example', 'down-1')
    assert p['org'] == 'umcg'   # it sees what is already recorded; `flask join-org` adds the rest later


def test_join_org_command_puts_an_existing_platform_in_the_organisation(world, org_registration):
    platform_id = store.save_platform('https://lms-old.example', 'old-1', 'https://lms-old.example/auth',
                                      'https://lms-old.example/token', 'https://lms-old.example/jwks', ['1'])
    runner = tool.app.test_cli_runner()
    result = runner.invoke(args=['join-org', str(platform_id), 'umcg'])
    assert result.exit_code == 0, result.output
    assert store.get_platform(platform_id)['org'] == 'umcg'
    assert {'u-1', 'u-2'} <= {row['content_id'] for row in store.platform_contents(platform_id)}
    assert runner.invoke(args=['join-org', '9999', 'umcg']).exit_code != 0


def test_init_db_adds_the_organisation_columns_to_an_old_database(tmp_path):
    import sqlalchemy
    engine = sqlalchemy.create_engine(f'sqlite:///{tmp_path}/old.db')
    with engine.begin() as conn:
        conn.execute(sqlalchemy.text('CREATE TABLE platforms (id INTEGER PRIMARY KEY, issuer VARCHAR(255))'))
        conn.execute(sqlalchemy.text('CREATE TABLE contents (content_id VARCHAR(64) PRIMARY KEY, platform_id INTEGER)'))
    real = store.engine
    store.engine = engine
    try:
        store.init_db()
        store.init_db()   # twice: nothing to add the second time
        names = {c['name'] for c in sqlalchemy.inspect(engine).get_columns('platforms')}
        assert 'org' in names and 'org' in {c['name'] for c in sqlalchemy.inspect(engine).get_columns('contents')}
    finally:
        store.engine = real
