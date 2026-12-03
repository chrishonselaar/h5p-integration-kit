#!/usr/bin/env python3
"""
H5P LTI 1.3 Tool
================
Lets an LMS (Moodle, Canvas, Brightspace, ...) use H5P content from the kit's H5P server,
with nothing installed in the LMS but its standard "External tool" (LTI 1.3).

- Dynamic Registration: an LMS admin pastes one URL (/lti/register) and the LMS is connected
- Deep Linking: a teacher adding an activity picks or creates H5P content in the tool
- Launch: students play the content; the score goes to the LMS gradebook (AGS)
- Tenants: every connected LMS (platform) sees and edits only its own content

Run:
    pip install -r requirements.txt
    python app.py

Settings (environment variables, see README.md): APP_URL, H5P_SERVER, H5P_TOOL_SECRET,
H5P_API_TOKEN, H5P_ORG, DATABASE_URL, SECRET_KEY, LTI_REGISTRATION_KEY, LTI_REGISTRATION_ORG, LTI_TOOL_NAME, LTI_KEY_DIR, HOST, PORT.
"""

import base64
import hashlib
import hmac
import json
import os
import secrets
import time
from datetime import datetime, timezone
from urllib.parse import quote, urlencode, urlparse

import click
import requests
from flask import Flask, abort, jsonify, redirect, render_template, request, session, url_for
from pylti1p3.assignments_grades import AssignmentsGradesService
from pylti1p3.contrib.flask import FlaskCacheDataStorage, FlaskMessageLaunch, FlaskOIDCLogin, FlaskRequest
from pylti1p3.deep_link_resource import DeepLinkResource
from pylti1p3.deployment import Deployment
from pylti1p3.grade import Grade
from pylti1p3.lineitem import LineItem
from pylti1p3.registration import Registration
from pylti1p3.roles import DesignerRole, StaffRole, TeacherRole
from pylti1p3.service_connector import ServiceConnector
from pylti1p3.tool_config.abstract import ToolConfAbstract

import store

BASE_DIR = os.path.dirname(os.path.abspath(__file__))

APP_URL = os.environ.get('APP_URL', 'http://localhost:5001').rstrip('/')
# The H5P server as the browser sees it (player iframe, editor window)
H5P_SERVER = os.environ.get('H5P_SERVER', 'http://localhost:3000').rstrip('/')
# Shared with the H5P server (its H5P_TOOL_SECRET). Without it the editor links are unsigned,
# which only works with an H5P server that is not in protected mode (development).
H5P_TOOL_SECRET = os.environ.get('H5P_TOOL_SECRET', '')
# The organisation this tool's LMSes belong to on the H5P server (e.g. its slide library); sent in editor tickets
H5P_ORG = os.environ.get('H5P_ORG', '')
# The H5P server's admin password, for server-to-server calls (assign-content, join-org, registration)
H5P_API_TOKEN = os.environ.get('H5P_API_TOKEN', '')
# When set, Dynamic Registration needs ?key=<this> in the registration URL
LTI_REGISTRATION_KEY = os.environ.get('LTI_REGISTRATION_KEY', '')
# An LMS that registers with that key joins this organisation of the H5P server (usually the same as H5P_ORG):
# its teachers see and edit all of the organisation's content, together with the organisation's other LMSes,
# straight after registering. Needs LTI_REGISTRATION_KEY (else anyone could join) and H5P_API_TOKEN.
LTI_REGISTRATION_ORG = os.environ.get('LTI_REGISTRATION_ORG', '') if LTI_REGISTRATION_KEY else ''
# The name teachers see in the LMS's activity chooser. Not plain "H5P": Moodle has a core activity
# with that name.
LTI_TOOL_NAME = os.environ.get('LTI_TOOL_NAME', 'H5P (hosted)')
# The registration page's heading and first paragraph, for the LMS admin who opens the registration link.
# Say what the admin connects to and why (e.g. "Connect aNewSpring to the Example University H5P test
# environment"); the default only names the tool.
LTI_REGISTER_TITLE = os.environ.get('LTI_REGISTER_TITLE', '') or f'Connect your LMS to {LTI_TOOL_NAME}'
LTI_REGISTER_INTRO = os.environ.get('LTI_REGISTER_INTRO', '') or (
    'For the administrator of your LMS. After this, teachers add H5P content to their courses as an activity, '
    "and students' scores go to the gradebook.")

app = Flask(__name__)
app.secret_key = os.environ.get('SECRET_KEY') or 'change-this-in-production-use-random-key'
# The LMS shows the tool in an iframe on another site, so the session cookie must be sent
# cross-site: SameSite=None, which browsers only accept with Secure (https, or localhost).
app.config.update(SESSION_COOKIE_SAMESITE='None', SESSION_COOKIE_SECURE=True, SESSION_COOKIE_HTTPONLY=True)

AGS_SCORE = 'https://purl.imsglobal.org/spec/lti-ags/scope/score'
AGS_LINEITEM = 'https://purl.imsglobal.org/spec/lti-ags/scope/lineitem'
AGS_RESULT = 'https://purl.imsglobal.org/spec/lti-ags/scope/result.readonly'
CLAIM = 'https://purl.imsglobal.org/spec/lti/claim/'

# ============================================================================
# Keys: one RSA key pair for all platforms (created on first start)
# ============================================================================

KEY_DIR = os.environ.get('LTI_KEY_DIR', BASE_DIR)
PRIVATE_KEY_FILE = os.path.join(KEY_DIR, 'private.key')
PUBLIC_KEY_FILE = os.path.join(KEY_DIR, 'public.key')


def ensure_keys():
    if os.path.exists(PRIVATE_KEY_FILE):
        return
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    with open(PRIVATE_KEY_FILE, 'wb') as f:
        f.write(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.TraditionalOpenSSL,
                                  serialization.NoEncryption()))
    os.chmod(PRIVATE_KEY_FILE, 0o600)
    with open(PUBLIC_KEY_FILE, 'wb') as f:
        f.write(key.public_key().public_bytes(serialization.Encoding.PEM,
                                              serialization.PublicFormat.SubjectPublicKeyInfo))
    print('Created a new key pair: private.key, public.key')


def read_key(path):
    with open(path) as f:
        return f.read()


# ============================================================================
# Platforms (connected LMSes) from the database
# ============================================================================

class ToolConfDb(ToolConfAbstract):
    """pylti1p3 tool configuration backed by the platforms table."""

    def check_iss_has_one_client(self, iss):
        return False

    def check_iss_has_many_clients(self, iss):
        return True

    def _registration(self, platform):
        if not platform:
            return None
        reg = Registration()
        reg.set_issuer(platform['issuer']).set_client_id(platform['client_id']) \
            .set_auth_login_url(platform['auth_login_url']).set_auth_token_url(platform['auth_token_url']) \
            .set_key_set_url(platform['key_set_url']).set_tool_private_key(read_key(PRIVATE_KEY_FILE)) \
            .set_tool_public_key(read_key(PUBLIC_KEY_FILE))
        if platform['auth_audience']:
            reg.set_auth_audience(platform['auth_audience'])
        return reg

    def find_registration_by_issuer(self, iss, *args, **kwargs):
        return self._registration(store.find_platform(iss))

    def find_registration_by_params(self, iss, client_id, *args, **kwargs):
        return self._registration(store.find_platform(iss, client_id))

    def find_deployment(self, iss, deployment_id):
        return self._deployment(store.find_platform(iss), deployment_id)

    def find_deployment_by_params(self, iss, deployment_id, client_id, *args, **kwargs):
        return self._deployment(store.find_platform(iss, client_id), deployment_id)

    @staticmethod
    def _deployment(platform, deployment_id):
        if not platform or deployment_id not in json.loads(platform['deployment_ids']):
            return None
        return Deployment().set_deployment_id(deployment_id)


tool_conf = ToolConfDb()


def launch_storage():
    return FlaskCacheDataStorage(store.DbCache())


def import_tool_config_json():
    """Platforms from the older tool_config.json (e.g. the Saltire test platform) go into the database."""
    path = os.path.join(BASE_DIR, 'tool_config.json')
    if not os.path.exists(path):
        return
    with open(path) as f:
        config = json.load(f)
    for issuer, entries in config.items():
        for entry in entries if isinstance(entries, list) else [entries]:
            store.save_platform(issuer, entry['client_id'], entry['auth_login_url'], entry['auth_token_url'],
                                entry['key_set_url'], entry.get('deployment_ids', []),
                                auth_audience=entry.get('auth_audience'))


# ============================================================================
# Helpers
# ============================================================================

def b64url(data):
    return base64.urlsafe_b64encode(data).rstrip(b'=').decode()


def sign(*parts):
    """HMAC with the Flask secret: CSRF tokens for forms and the score endpoint."""
    return hmac.new(app.secret_key.encode(), '|'.join(parts).encode(), hashlib.sha256).hexdigest()


def tool_signature(message):
    """HMAC with the secret shared with the H5P server."""
    return b64url(hmac.new(H5P_TOOL_SECRET.encode(), message.encode(), hashlib.sha256).digest())


# How long a play pass lets the student's browser open the content (the H5P server accepts at most 24 hours)
PLAY_PASS_SECONDS = 8 * 3600


def player_src(content_id):
    """The player URL for the iframe. With the shared secret it carries a signed play pass, so content of a
    private organisation (the H5P server's H5P_PRIVATE_ORGS) opens for this launch; public content ignores it."""
    src = f'{H5P_SERVER}/play/{quote(str(content_id), safe="")}'
    if not H5P_TOOL_SECRET:
        return src
    payload = b64url(json.dumps({'contentId': str(content_id), 'exp': int(time.time()) + PLAY_PASS_SECONDS},
                                separators=(',', ':')).encode())
    return f'{src}?' + urlencode({'pass': f'{payload}.{tool_signature("h5p-play-pass." + payload)}'})


def current_launch(launch_id, instructor=False):
    """The launch this browser session started; with instructor=True only for teachers."""
    if not launch_id or launch_id not in session.get('launches', []):
        abort(403, 'This page only works from an activity in your LMS. Open the activity again.')
    launch = store.get_launch(launch_id)
    if not launch:
        abort(403, 'Launch not found. Open the activity again.')
    if instructor and not launch['is_instructor']:
        abort(403, 'Only teachers can do this.')
    return launch


def is_teacher(data):
    """Teachers, staff and course designers (LTI role ContentDeveloper) may pick and edit content."""
    return any(role(data).check() for role in (TeacherRole, StaffRole, DesignerRole))


def custom_content_id(data):
    """The content set in the activity's custom parameters (h5p_content_id=...), or ''."""
    return str((data.get(CLAIM + 'custom') or {}).get('h5p_content_id', '')).strip()


def content_for_launch(data, platform_id):
    """
    Which content a launch shows: the activity's custom parameter if set (Deep Linking puts it there),
    otherwise the content a teacher chose for this activity in the tool (LMSes without Deep Linking).
    """
    resource_link_id = (data.get(CLAIM + 'resource_link') or {}).get('id')
    return custom_content_id(data) or (resource_link_id and store.activity_content(
        platform_id, data.get(CLAIM + 'deployment_id'), resource_link_id)) or ''


def launch_data(launch_id):
    return FlaskMessageLaunch.from_cache(launch_id, FlaskRequest(), tool_conf,
                                         launch_data_storage=launch_storage()).get_launch_data()


def may_use_content(content_id, platform_id):
    """Content belongs to this platform or its organisation, or to no platform yet (added by the H5P server admin)."""
    return store.content_owner(content_id) is None or store.may_edit(content_id, platform_id)


def h5p_origin():
    parsed = urlparse(H5P_SERVER)
    return f'{parsed.scheme}://{parsed.netloc}'


@app.context_processor
def template_globals():
    return {'h5p_server': H5P_SERVER, 'h5p_origin': h5p_origin(), 'app_url': APP_URL}


@app.errorhandler(403)
def forbidden(error):
    return render_template('message.html', title='Not allowed', message=error.description), 403


# ============================================================================
# LTI 1.3: login, launch, keys
# ============================================================================

@app.route('/lti/login', methods=['GET', 'POST'])
def lti_login():
    """OIDC login initiation: the LMS sends the browser here first."""
    flask_request = FlaskRequest()
    target_link_uri = flask_request.get_param('target_link_uri')
    oidc_login = FlaskOIDCLogin(flask_request, tool_conf, launch_data_storage=launch_storage())
    return oidc_login.enable_check_cookies().redirect(target_link_uri)


@app.route('/lti/launch', methods=['POST'])
def lti_launch():
    """The LMS posts the signed launch (id_token) here after the login."""
    message_launch = FlaskMessageLaunch(FlaskRequest(), tool_conf, launch_data_storage=launch_storage())
    data = message_launch.get_launch_data()   # validates the id_token
    launch_id = message_launch.get_launch_id()

    aud = data.get('aud')
    client_id = data.get('azp') or (aud[0] if isinstance(aud, list) else aud)
    platform = store.find_platform(data['iss'], client_id)
    is_instructor = is_teacher(data)
    content_id = content_for_launch(data, platform['id'])
    ags_claim = data.get('https://purl.imsglobal.org/spec/lti-ags/claim/endpoint')

    store.save_launch(
        launch_id=launch_id,
        platform_id=platform['id'],
        deployment_id=data.get(CLAIM + 'deployment_id'),
        user_id=data['sub'],
        resource_link_id=(data.get(CLAIM + 'resource_link') or {}).get('id'),
        h5p_content_id=content_id or None,
        is_instructor=int(is_instructor),
        ags_claim=json.dumps(ags_claim) if ags_claim else None,
    )
    session['launches'] = (session.get('launches', []) + [launch_id])[-20:]

    if message_launch.is_deep_link_launch():
        return redirect(url_for('picker', launch=launch_id))
    if not content_id:
        if is_instructor:
            return redirect(url_for('picker', launch=launch_id))
        return render_template('message.html', title='Not ready yet',
                               message='Your teacher has not chosen the H5P content for this activity yet.')
    if not may_use_content(content_id, platform['id']):
        abort(403, 'This content belongs to another organisation.')
    return render_activity(store.get_launch(launch_id), data)


@app.route('/lti/activity')
def activity():
    """The activity's content, shown again after a teacher chose it in the tool."""
    launch = current_launch(request.args.get('launch'))
    if not launch['h5p_content_id']:
        return redirect(url_for('picker', launch=launch['launch_id'])) if launch['is_instructor'] else \
            render_template('message.html', title='Not ready yet',
                            message='Your teacher has not chosen the H5P content for this activity yet.')
    return render_activity(launch, launch_data(launch['launch_id']) if launch['is_instructor'] else {})


def render_activity(launch, data):
    """
    The player. A teacher gets a bar above the content: Edit (content of their own LMS, as /lti/editor
    allows) and Choose other content (unless a custom parameter fixes the content). LMSes without Deep
    Linking, e.g. aNewSpring, offer no other way to the editor or the content list.
    """
    content_id = launch['h5p_content_id']
    teacher = bool(launch['is_instructor'])
    return render_player(launch['launch_id'], content_id,
                         teacher_can_edit=teacher and store.may_edit(content_id, launch['platform_id']),
                         teacher_can_choose=teacher and bool(launch['resource_link_id']) and not custom_content_id(data))


def render_player(launch_id, content_id, teacher_can_edit=False, teacher_can_choose=False):
    edit_url = url_for('open_editor', launch=launch_id, content=content_id) if teacher_can_edit else None
    choose_url = url_for('picker', launch=launch_id) if teacher_can_choose else None
    return render_template('player.html', launch_id=launch_id, content_id=content_id, edit_url=edit_url,
                           choose_url=choose_url, player_src=player_src(content_id), csrf=sign('score', launch_id))


@app.route('/.well-known/jwks.json')
def jwks():
    """Public key the LMS uses to check the tool's signatures (grade requests, deep link responses)."""
    return jsonify({'keys': [Registration.get_jwk(read_key(PUBLIC_KEY_FILE))]})


# ============================================================================
# Teachers: pick or create content (Deep Linking, or a launch without content)
# ============================================================================

@app.route('/lti/picker')
def picker():
    launch = current_launch(request.args.get('launch'), instructor=True)
    message_launch = FlaskMessageLaunch.from_cache(launch['launch_id'], FlaskRequest(), tool_conf,
                                                   launch_data_storage=launch_storage())
    deep_link = message_launch.is_deep_link_launch()
    return render_template('picker.html', launch_id=launch['launch_id'], deep_link=deep_link,
                           # without Deep Linking, "Use this" links the content to this activity in the tool
                           for_activity=not deep_link and bool(launch['resource_link_id'])
                           and not custom_content_id(message_launch.get_launch_data()),
                           current_id=launch['h5p_content_id'],
                           contents=store.platform_contents(launch['platform_id']),
                           new_id=request.args.get('new'),
                           csrf=sign('picker', launch['launch_id']))


@app.route('/lti/deep-link', methods=['POST'])
def deep_link_select():
    """Send the chosen content back to the LMS, which creates the activity with it."""
    launch = current_launch(request.form.get('launch'), instructor=True)
    if not hmac.compare_digest(request.form.get('csrf', ''), sign('picker', launch['launch_id'])):
        abort(403, 'The form expired. Reload the page.')
    content_id = request.form['content_id']
    owned = {c['content_id']: c for c in store.platform_contents(launch['platform_id'])}
    if content_id not in owned:
        abort(403, 'This content does not belong to your organisation.')
    title = owned[content_id]['title'] or 'H5P'

    message_launch = FlaskMessageLaunch.from_cache(launch['launch_id'], FlaskRequest(), tool_conf,
                                                   launch_data_storage=launch_storage())
    if not message_launch.is_deep_link_launch():
        abort(400, 'This launch was not a content selection.')
    resource = DeepLinkResource() \
        .set_url(f'{APP_URL}/lti/launch') \
        .set_title(title) \
        .set_custom_params({'h5p_content_id': content_id}) \
        .set_lineitem(LineItem().set_score_maximum(100).set_label(title).set_tag('h5p'))
    return message_launch.get_deep_link().output_response_form([resource])


@app.route('/lti/activity-content', methods=['POST'])
def use_for_activity():
    """Without Deep Linking: remember the chosen content for this activity; everyone who opens it gets it."""
    launch = current_launch(request.form.get('launch'), instructor=True)
    if not hmac.compare_digest(request.form.get('csrf', ''), sign('picker', launch['launch_id'])):
        abort(403, 'The form expired. Reload the page.')
    if not launch['resource_link_id']:
        abort(400, 'This launch did not come from an activity. Open the activity in your course.')
    if custom_content_id(launch_data(launch['launch_id'])):
        abort(400, "This activity's custom parameter h5p_content_id sets its content. Change it there.")
    content_id = request.form.get('content_id', '')
    if not store.may_edit(content_id, launch['platform_id']):
        abort(403, 'This content does not belong to your organisation.')
    store.set_activity_content(launch['platform_id'], launch['deployment_id'], launch['resource_link_id'],
                               content_id, launch['user_id'])
    store.set_launch_content(launch['launch_id'], content_id)
    return redirect(url_for('activity', launch=launch['launch_id']))


@app.route('/lti/preview/<content_id>')
def preview(content_id):
    """A teacher plays content before choosing it (scores are not sent)."""
    launch = current_launch(request.args.get('launch'), instructor=True)
    if not may_use_content(content_id, launch['platform_id']):
        abort(403, 'This content belongs to another organisation.')
    return render_template('player.html', launch_id=launch['launch_id'], content_id=content_id,
                           player_src=player_src(content_id), csrf='', preview=True)


@app.route('/lti/editor')
def open_editor():
    """Open the H5P editor (new content, or content of this platform) with a signed, short-lived ticket."""
    launch = current_launch(request.args.get('launch'), instructor=True)
    content_id = request.args.get('content')
    if content_id and not store.may_edit(content_id, launch['platform_id']):
        abort(403, 'You can only edit content of your own organisation.')

    jti = secrets.token_urlsafe(16)
    store.DbCache().set(f'ticket:{jti}', {'launch_id': launch['launch_id'], 'content_id': content_id}, 7200)
    return_url = f'{APP_URL}/lti/editor/done?' + urlencode({'launch': launch['launch_id'], 'ticket': jti})
    if not H5P_TOOL_SECRET:
        target = f'/edit/{content_id}' if content_id else '/new'
        return redirect(f'{H5P_SERVER}{target}?' + urlencode({'returnUrl': return_url}))

    payload = b64url(json.dumps({
        'scope': 'edit' if content_id else 'new', 'contentId': content_id, 'sub': launch['user_id'],
        'returnUrl': return_url, 'jti': jti, 'exp': int(time.time()) + 300, **({'org': H5P_ORG} if H5P_ORG else {}),
    }, separators=(',', ':')).encode())
    ticket = f'{payload}.{tool_signature("h5p-editor-ticket." + payload)}'
    return redirect(f'{H5P_SERVER}/editor/start?' + urlencode({'ticket': ticket}))


@app.route('/lti/editor/done')
def editor_done():
    """The H5P server sends the editor window here after saving: record that this platform owns the content."""
    launch = current_launch(request.args.get('launch'), instructor=True)
    jti = request.args.get('ticket', '')
    ticket = store.DbCache().get(f'ticket:{jti}')
    content_id = request.args.get('contentId', '')
    title = request.args.get('title') or 'Untitled'
    if not ticket or ticket['launch_id'] != launch['launch_id']:
        abort(403, 'The editor link expired. Open the editor again.')
    if not content_id:   # cancelled
        return render_template('editor_done.html', content_id='')
    if H5P_TOOL_SECRET and not hmac.compare_digest(
            request.args.get('sig', ''), tool_signature(f'h5p-editor-saved.{jti}.{content_id}')):
        abort(403, 'The H5P server did not confirm this save.')
    if ticket['content_id'] and ticket['content_id'] != content_id:
        abort(403, 'Saved content does not match the ticket.')
    if not store.claim_content(content_id, launch['platform_id'], title, launch['user_id']):
        abort(403, 'This content belongs to another organisation.')
    return render_template('editor_done.html', content_id=content_id)


# ============================================================================
# Scores: the player page posts the H5P result here; the tool sends it to the LMS
# ============================================================================

@app.route('/lti/score', methods=['POST'])
def lti_score():
    data = request.get_json(silent=True) or {}
    launch = current_launch(data.get('launch_id'))
    if not hmac.compare_digest(request.headers.get('X-CSRF-Token', ''), sign('score', launch['launch_id'])):
        abort(403, 'Bad token')
    if data.get('contentId') != launch['h5p_content_id']:
        return jsonify({'status': 'ignored', 'reason': 'other content'})

    statement = data.get('statement') or {}
    # Questions inside a container (Question Set, Course Presentation...) send their own
    # statements; only the statement about the whole content is the grade.
    if (statement.get('context') or {}).get('contextActivities', {}).get('parent'):
        return jsonify({'status': 'ignored', 'reason': 'sub-content statement'})
    score = (statement.get('result') or {}).get('score') or {}
    try:
        raw, maximum = float(score['raw']), float(score['max'])
    except (KeyError, TypeError, ValueError):
        return jsonify({'status': 'ignored', 'reason': 'no score'})
    if maximum <= 0 or not 0 <= raw <= maximum:
        return jsonify({'status': 'ignored', 'reason': 'score out of range'}), 400

    grade_id = store.add_grade(launch['launch_id'], raw, maximum)
    result = {'status': 'stored', 'score': raw / maximum, 'sent_to_lms': False}
    try:
        result['sent_to_lms'] = send_grade_to_lms(launch, raw, maximum)
        store.mark_grade(grade_id, result['sent_to_lms'])
    except Exception as e:   # keep the grade; `flask --app app retry-grades` sends it later
        app.logger.warning('AGS grade passback failed for launch %s: %s', launch['launch_id'], e)
        store.mark_grade(grade_id, False, str(e))
        result['error'] = 'The LMS did not accept the grade; it will be retried.'
    return jsonify(result)


def send_grade_to_lms(launch, raw_score, max_score):
    """
    Send a score to the LMS gradebook with LTI Assignment and Grade Services (AGS).
    Returns False when the launch has no AGS endpoint (e.g. the activity takes no grades).
    """
    ags_claim = json.loads(launch['ags_claim']) if launch['ags_claim'] else None
    if not ags_claim or AGS_SCORE not in ags_claim.get('scope', []):
        return False
    platform = store.get_platform(launch['platform_id'])
    registration = tool_conf.find_registration_by_params(platform['issuer'], platform['client_id'])
    ags = AssignmentsGradesService(ServiceConnector(registration), ags_claim)

    grade = Grade()
    grade.set_score_given(raw_score) \
        .set_score_maximum(max_score) \
        .set_timestamp(datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%S+00:00')) \
        .set_activity_progress('Completed') \
        .set_grading_progress('FullyGraded') \
        .set_user_id(launch['user_id'])

    # The LMS sends the activity's own line item when the activity takes grades; otherwise
    # find or create one for this resource link.
    lineitem = None
    if not ags_claim.get('lineitem'):
        lineitem = LineItem().set_tag('h5p').set_score_maximum(100).set_label('H5P') \
            .set_resource_link_id(launch['resource_link_id'])
    ags.put_grade(grade, lineitem)
    return True


# ============================================================================
# LTI Dynamic Registration: the LMS admin pastes APP_URL/lti/register
# ============================================================================

MANUAL_FIELDS = [   # (form name, label, what LMSes also call it)
    ('issuer', 'Issuer', 'Platform ID'),
    ('client_id', 'Client ID', ''),
    ('deployment_id', 'Deployment ID', ''),
    ('auth_login_url', 'Authentication Request URL', 'OIDC authentication URL'),
    ('auth_token_url', 'Access Token URL', 'OAuth2 token URL'),
    ('key_set_url', 'Public Keyset URL', 'JWKS URL'),
]


def tool_addresses():
    """What an admin pastes into an LMS that has no Dynamic Registration."""
    return [('Tool URL / Target link URI', f'{APP_URL}/lti/launch'),
            ('Initiate Login URL', f'{APP_URL}/lti/login'),
            ('Redirection URL(s)', f'{APP_URL}/lti/launch'),
            ('Public Keyset URL (this tool\'s)', f'{APP_URL}/.well-known/jwks.json')]


def https_url(value):
    """Only https, except while the tool itself runs on http (local development)."""
    schemes = ('https://', 'http://') if APP_URL.startswith('http://') else ('https://',)
    return value.startswith(schemes) and len(value) > len('https://x')


def register_manually(form):
    """An LMS without Dynamic Registration: the admin types the six values the LMS gave them. Returns errors."""
    values = {name: form.get(name, '').strip() for name, _, _ in MANUAL_FIELDS}
    labels = {name: label for name, label, _ in MANUAL_FIELDS}
    errors = [f'{labels[n]} is empty.' for n, v in values.items() if not v]
    errors += [f'{labels[n]} must be a web address starting with https://.' for n in
               ('issuer', 'auth_login_url', 'auth_token_url', 'key_set_url') if values[n] and not https_url(values[n])]
    if errors:
        return errors
    if store.find_platform(values['issuer'], values['client_id']):
        return ['This LMS (issuer and client ID) is already connected. To change it, contact the tool provider.']
    try:   # a typo here would only show at the first launch
        keys = requests.get(values['key_set_url'], timeout=10).json().get('keys')
        if not isinstance(keys, list) or not keys:
            raise ValueError
    except Exception:
        return ['The Public Keyset URL does not return the LMS\'s public keys. Check that you copied it whole.']
    platform_id = store.save_platform(values['issuer'], values['client_id'], values['auth_login_url'],
                                      values['auth_token_url'], values['key_set_url'], [values['deployment_id']])
    app.logger.warning('Platform %s (%s) registered by hand through the registration page',
                       platform_id, values['issuer'])
    join_registration_org(platform_id)
    return []


@app.route('/lti/register', methods=['GET', 'POST'])
def lti_register():
    """
    LTI Dynamic Registration (Moodle 4.1+, Canvas, Brightspace...). The LMS opens this URL with
    openid_configuration and registration_token; the tool registers itself and the LMS gets a
    client_id. Moodle then lists the tool as pending until the admin activates it.

    Opened in a browser, the same URL is a page for LMSes without Dynamic Registration (e.g.
    aNewSpring): the addresses to paste into the LMS, and a form for the values the LMS gives back.
    """
    key = request.values.get('key', '')
    if LTI_REGISTRATION_KEY and not hmac.compare_digest(key, LTI_REGISTRATION_KEY):
        abort(403, 'This registration link is not valid. Ask the tool provider for a new one.')
    if request.method == 'POST':
        errors = register_manually(request.form)
        if not errors:
            return render_template('registered.html', issuer=request.form['issuer'].strip(), manual=True,
                                   tool_url=f'{APP_URL}/lti/launch')
        return render_template('register.html', key=key, fields=MANUAL_FIELDS, addresses=tool_addresses(),
                               title=LTI_REGISTER_TITLE, intro=LTI_REGISTER_INTRO,
                               registration_url=registration_link(key), errors=errors, form=request.form), 400
    config_url = request.args.get('openid_configuration', '')
    token = request.args.get('registration_token', '')
    if not config_url.startswith(('https://', 'http://')):
        return render_template('register.html', key=key, fields=MANUAL_FIELDS, addresses=tool_addresses(),
                               title=LTI_REGISTER_TITLE, intro=LTI_REGISTER_INTRO,
                               registration_url=registration_link(key), errors=[], form={})

    platform_config = requests.get(config_url, timeout=15).json()
    issuer = platform_config['issuer']
    # The configuration must come from the issuer itself (LTI Dynamic Registration, section 3.5.1)
    if not config_url.startswith(issuer.rstrip('/') + '/') and config_url != issuer:
        abort(400, 'The platform configuration does not match its issuer.')

    tool_registration = {
        'application_type': 'web',
        'response_types': ['id_token'],
        'grant_types': ['implicit', 'client_credentials'],
        'initiate_login_uri': f'{APP_URL}/lti/login',
        'redirect_uris': [f'{APP_URL}/lti/launch'],
        'client_name': LTI_TOOL_NAME,
        'jwks_uri': f'{APP_URL}/.well-known/jwks.json',
        'token_endpoint_auth_method': 'private_key_jwt',
        'scope': ' '.join([AGS_SCORE, AGS_LINEITEM, AGS_RESULT]),
        'https://purl.imsglobal.org/spec/lti-tool-configuration': {
            'domain': urlparse(APP_URL).netloc,
            'target_link_uri': f'{APP_URL}/lti/launch',
            'description': 'Interactive H5P content, hosted outside the LMS',
            # Only the LMS's own pseudonymous user id: the tool needs no names or e-mail addresses
            'claims': ['iss', 'sub'],
            'messages': [
                {'type': 'LtiResourceLinkRequest', 'target_link_uri': f'{APP_URL}/lti/launch'},
                {'type': 'LtiDeepLinkingRequest', 'target_link_uri': f'{APP_URL}/lti/launch',
                 'label': LTI_TOOL_NAME, 'placements': ['ContentArea']},
            ],
        },
    }
    headers = {'Authorization': f'Bearer {token}'} if token else {}
    response = requests.post(platform_config['registration_endpoint'], json=tool_registration,
                             headers=headers, timeout=15)
    if response.status_code >= 400:
        app.logger.warning('Registration refused by %s: %s', issuer, response.text[:500])
        return render_template('message.html', title='Registration failed',
                               message=f'The LMS refused the registration ({response.status_code}).'), 502
    registered = response.json()
    tool_config = registered.get('https://purl.imsglobal.org/spec/lti-tool-configuration', {})
    deployment_id = tool_config.get('deployment_id')
    platform_id = store.save_platform(
        issuer, registered['client_id'],
        auth_login_url=platform_config['authorization_endpoint'],
        auth_token_url=platform_config['token_endpoint'],
        key_set_url=platform_config['jwks_uri'],
        deployment_ids=[deployment_id] if deployment_id else [],
        name=(platform_config.get('https://purl.imsglobal.org/spec/lti-platform-configuration') or {})
        .get('product_family_code'),
        auth_audience=platform_config.get('authorization_server'),
    )
    join_registration_org(platform_id)
    return render_template('registered.html', issuer=issuer)


def org_items(org):
    """The organisation's content on the H5P server: dicts with id, title and created_at (naive UTC)."""
    headers = {'Authorization': f'Bearer {H5P_API_TOKEN}'} if H5P_API_TOKEN else {}
    response = requests.get(f'{H5P_SERVER}/api/content', params={'org': org}, headers=headers, timeout=60)
    response.raise_for_status()
    return [{'id': str(c['id']), 'title': c.get('title'), 'created_at': utc_naive(c.get('created'))}
            for c in response.json().get('content', []) if c.get('org') == org]


def join_org(platform_id, org):
    """Put a platform in an organisation and record the organisation's content, so the platform shares it.
    Returns how many content rows were added or changed."""
    store.set_platform_org(platform_id, org)
    return store.add_org_contents(org, platform_id, org_items(org))


def join_registration_org(platform_id):
    """After registration with the key: the LMS joins LTI_REGISTRATION_ORG. A failure to reach the H5P server
    does not undo the registration: the LMS then sees the content already recorded, and `flask join-org`
    adds the rest."""
    if not LTI_REGISTRATION_ORG:
        return
    store.set_platform_org(platform_id, LTI_REGISTRATION_ORG)
    try:
        added = join_org(platform_id, LTI_REGISTRATION_ORG)
        app.logger.warning('Platform %s joined organisation %s (%s content rows added or changed)',
                           platform_id, LTI_REGISTRATION_ORG, added)
    except Exception as error:
        app.logger.error('Platform %s joined organisation %s, but its content list failed: %s. '
                         'Run: flask join-org %s %s', platform_id, LTI_REGISTRATION_ORG, error,
                         platform_id, LTI_REGISTRATION_ORG)


def registration_link(key):
    return f'{APP_URL}/lti/register' + (f'?key={quote(key)}' if key else '')


# ============================================================================
# Information pages
# ============================================================================

@app.route('/')
def home():
    return render_template('home.html', registration_url=f'{APP_URL}/lti/register',
                           needs_key=bool(LTI_REGISTRATION_KEY))


@app.route('/lti/config')
def lti_config():
    """Values for registering the tool by hand (when the LMS has no Dynamic Registration)."""
    return jsonify({
        'tool_name': LTI_TOOL_NAME,
        'registration_url': f'{APP_URL}/lti/register',
        'oidc_initiation_url': f'{APP_URL}/lti/login',
        'target_link_uri': f'{APP_URL}/lti/launch',
        'redirect_uris': [f'{APP_URL}/lti/launch'],
        'jwks_url': f'{APP_URL}/.well-known/jwks.json',
        'deep_linking_url': f'{APP_URL}/lti/launch',
        'custom_parameters': {'h5p_content_id': 'Optional. The H5P content to launch; Deep Linking sets it. Without '
                                                'it, a teacher picks the content when first opening the activity'},
        'scopes': [AGS_SCORE, AGS_LINEITEM, AGS_RESULT],
    })


@app.route('/health')
def health():
    return jsonify({'status': 'ok'})


# ============================================================================
# Command line (flask --app app <command>)
# ============================================================================

@app.cli.command('list-platforms')
def list_platforms_command():
    """Show the connected LMSes."""
    for p in store.list_platforms():
        click.echo(f"{p['id']}: {p['issuer']}  client_id={p['client_id']}  deployments={p['deployment_ids']}")


@app.cli.command('add-platform')
@click.option('--issuer', required=True)
@click.option('--client-id', required=True)
@click.option('--deployment-id', required=True, multiple=True)
@click.option('--auth-login-url', required=True)
@click.option('--auth-token-url', required=True)
@click.option('--key-set-url', required=True)
def add_platform_command(issuer, client_id, deployment_id, auth_login_url, auth_token_url, key_set_url):
    """Connect an LMS by hand (when it has no Dynamic Registration)."""
    platform_id = store.save_platform(issuer, client_id, auth_login_url, auth_token_url, key_set_url, deployment_id)
    click.echo(f'Platform {platform_id} saved.')


def utc_naive(iso):
    """An ISO date from the H5P server as naive UTC (how the store keeps dates), or None."""
    try:
        moment = datetime.fromisoformat(iso.replace('Z', '+00:00'))
    except (AttributeError, ValueError):
        return None
    return moment.astimezone(timezone.utc).replace(tzinfo=None) if moment.tzinfo else moment


@app.cli.command('assign-content')
@click.argument('content_id')
@click.argument('platform_id', type=int)
def assign_content_command(content_id, platform_id):
    """Give existing H5P content (e.g. imported by the admin) to a platform. Run it again for content the
    platform already has to refresh its title and date."""
    headers = {'Authorization': f'Bearer {H5P_API_TOKEN}'} if H5P_API_TOKEN else {}
    response = requests.get(f'{H5P_SERVER}/api/content/{content_id}', headers=headers, timeout=15)
    response.raise_for_status()
    meta = response.json()
    if not store.claim_content(content_id, platform_id, meta.get('title'), 'admin', created_at=utc_naive(meta.get('created'))):
        raise click.ClickException('That content belongs to another platform.')
    click.echo(f'Content {content_id} now belongs to platform {platform_id}.')


@app.cli.command('join-org')
@click.argument('platform_id', type=int)
@click.argument('org')
def join_org_command(platform_id, org):
    """Put a platform in an organisation of the H5P server: its teachers then see and edit all of that
    organisation's content, with the organisation's other platforms. Run it again to add content imported since."""
    if not store.get_platform(platform_id):
        raise click.ClickException(f'No platform {platform_id}.')
    added = join_org(platform_id, org)
    click.echo(f'Platform {platform_id} is in organisation {org}; {added} content rows added or changed.')


@app.cli.command('purge')
@click.option('--days', default=400, show_default=True, help='Keep launches and scores this many days.')
def purge_command(days):
    """Delete launches and scores older than --days (data retention)."""
    launches_deleted, scores_deleted = store.purge_older_than(days)
    click.echo(f'Deleted {launches_deleted} launches and {scores_deleted} scores older than {days} days.')


@app.cli.command('retry-grades')
def retry_grades_command():
    """Send grades the LMS did not accept earlier."""
    for row in store.unsent_grades():
        try:
            sent = send_grade_to_lms(row, row['score'], row['max_score'])
            store.mark_grade(row['id'], sent)
            click.echo(f"grade {row['id']}: {'sent' if sent else 'no grade service'}")
        except Exception as e:
            store.mark_grade(row['id'], False, str(e))
            click.echo(f"grade {row['id']}: failed: {e}")


ensure_keys()
store.init_db()
import_tool_config_json()
# With gunicorn --preload this ran before the workers fork; each worker opens its own connections
store.engine.dispose()

if __name__ == '__main__':
    print(f'''
    H5P LTI 1.3 Tool at {APP_URL}  (H5P server: {H5P_SERVER})
    Registration URL for the LMS admin: {APP_URL}/lti/register
    Database: {store.engine.url.render_as_string(hide_password=True)}
    ''')
    app.run(host=os.environ.get('HOST', '127.0.0.1'), port=int(os.environ.get('PORT', 5001)),
            debug=os.environ.get('FLASK_DEBUG') == '1')
