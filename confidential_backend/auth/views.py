from flask import Blueprint, current_app, redirect, request, url_for, session
from flask_cors import cross_origin
import json
import requests

from confidential_backend import PROXY_HEADERS
from confidential_backend.audit import audit_entry
from confidential_backend.auth.helpers import extract_payload, format_as_jwt
from confidential_backend.auth.jwk_manager import JWKManager
from confidential_backend.extensions import oauth


# A number of undesired attributes from the auth token - removed before logging
AUTH_TOKEN_LOG_FILTER = (
    "access_token",
    "refresh_token",
    "token_type",
    "expires_in",
    "refresh_expires_in",
    "scope",
    "id_token",
    "need_patient_banner",
    "not-before-policy",
    "smart_style_url",
)


blueprint = Blueprint('auth', __name__, url_prefix='/auth')

def get_extension_value(url, extensions):
    """Get the value of an extension, given the extension URL and list of extensions"""
    for extension in extensions:
        if extension.get('url') == url:
            for key, value in extension.items():
                if key.startswith('value'):
                    return value
            return extension[url]
    raise ValueError('extension url not present in any extension', url)


def discover_sof_client_params(fhir_base_url):
    default_client_config = {
        'name': 'sof',
        'client_kwargs': {'scope': current_app.config['SOF_CLIENT_SCOPES']},
    }

    # Configure private_key_jwt authentication if enabled
    use_private_key_jwt = current_app.config.get('SOF_USE_PRIVATE_KEY_JWT', True)
    if use_private_key_jwt:
        jwk_manager = JWKManager()
        jwk_manager.get_or_create_keys()
        private_key_pem = jwk_manager.get_private_key_pem()

        # Get JWK Set URL for client registration
        jwks_url = url_for('auth.jwks', _external=True)

        default_client_config.update({
            'client_id': current_app.config.get('SOF_CLIENT_ID'),
            'token_endpoint_auth_method': 'private_key_jwt',
            'client_secret': private_key_pem,  # authlib uses client_secret for private key in PEM format
        })
    else:
        # Fall back to client_secret authentication
        default_client_config.update({
            'client_id': current_app.config.get('SOF_CLIENT_ID'),
            'client_secret': current_app.config.get('SOF_CLIENT_SECRET'),
        })

    # explicit configuration - endpoints individually configured
    if (all((
        current_app.config.get('SOF_ACCESS_TOKEN_URL'),
        current_app.config.get('SOF_AUTHORIZE_URL'),
        current_app.config.get('SOF_JWKS_URL'),
    ))):
        return default_client_config | {
            'access_token_url': current_app.config['SOF_ACCESS_TOKEN_URL'],
            'authorize_url': current_app.config['SOF_AUTHORIZE_URL'],
            'jwks_uri': current_app.config['SOF_JWKS_URL'],
        }
        if use_private_key_jwt:
            config['jwks_uri'] = jwks_url
        return config

    if current_app.config.get("SOF_METADATA_URL"):
        return default_client_config | {
            'server_metadata_url': current_app.config['SOF_METADATA_URL'],
        }
        if use_private_key_jwt:
            config['jwks_uri'] = jwks_url
        return config

    # no explicit configuration, try expected discovery URLs
    # try .well-known URLs first
    for discovery_uri in ('/.well-known/smart-configuration', '/.well-known/openid-configuration'):
        well_known_url = f"{fhir_base_url}{discovery_uri}"
        try:
            well_known = requests.get(
                url=well_known_url,
                headers={'Accept': 'application/json'},
            )
            well_known.raise_for_status()

            config = {
                **default_client_config,
                'server_metadata_url': well_known_url,
            }
            if use_private_key_jwt:
                config['jwks_uri'] = jwks_url
            return config
        except requests.exceptions.HTTPError as e:
            pass

    # fallback to conformance statement
    metadata = requests.get(
        url=f"{fhir_base_url}/metadata",
        headers={'Accept': 'application/json'},
    )
    metadata.raise_for_status()
    metadata_security = metadata.json()['rest'][0].get('security')

    if metadata_security:
        authorize_url = get_extension_value(url='authorize', extensions=metadata_security['extension'][0]['extension'])
        token_url = get_extension_value(url='token', extensions=metadata_security['extension'][0]['extension'])

    config = default_client_config | {
        'access_token_url': token_url,
        'authorize_url': authorize_url,
    }
    if use_private_key_jwt:
        config['jwks_uri'] = jwks_url
    return config


def bytes_to_json(byte_string):
    """generate JSON from given byte_string

    given input such as: b'{\\r\\n  "access_token": "..."}'
    decode, clean and parse and return as JSON, or string
    if not parseable
    """
    try:
        decoded = byte_string.decode('utf-8')
    except (AttributeError, UnicodeDecodeError):
        return byte_string

    try:
        clean = decoded.replace('\\r\\n', '')
        json_data = json.loads(clean)
    except json.JSONDecodeError:
        return clean

    # Avoid noise in logs, remove a number of relatively useless attributes
    filter = current_app.config.get('AUTH_TOKEN_LOG_FILTER') or AUTH_TOKEN_LOG_FILTER
    keepers = {k:v for k,v in json_data.items() if k not in filter}
    return keepers


@blueprint.route('/launch')
def launch():
    """
    SMART-on-FHIR launch endpoint
    set /auth/launch as SoF App Launch URL
    """
    # being the effective reset from any previous launch, clear session data
    session.clear()

    if 'patient' in request.args:
        session['launch_patient'] = request.args['patient']
    iss = request.args['iss']
    current_app.logger.debug('iss from EHR: %s', iss)
    session['iss'] = iss

    launch = request.args.get('launch')
    if launch:
        # launch value received from EHR
        current_app.logger.debug('launch: %s', launch)

    sof_client_params = discover_sof_client_params(fhir_base_url=iss)
    oauth.register(**sof_client_params)

    # redirect URL to pass (as QS param) to EHR Authz server
    # EHR Authz server will redirect to this URL after authorization
    redirect_url = url_for('auth.authorize', _external=True)

    current_app.logger.debug('redirecting to EHR Authz. will return to: %s', redirect_url)

    current_app.logger.debug('passing iss as aud: %s', iss)
    return oauth.sof.authorize_redirect(
        redirect_uri=redirect_url,
        # SoF requires iss to be passed as aud querystring param
        aud=iss,
        # must pass launch param back when using EHR launch
        launch=launch,
    )


@blueprint.route('/authorize')
def authorize():
    """
    Direct identity provider to redirect here after auth
    """
    # raise 400 if error passed (as querystring params)
    if 'error' in request.args:
        error_details = {
            'error': request.args['error'],
            'error_description': request.args['error_description'],
        }
        return error_details, 400
    # authlib persists OAuth client details via secure cookie
    # if not '_sof_authlib_state_' in session:
        # return 'authlib state cookie missing; restart auth flow', 400

    # todo: define fetch_token function that requests JSON (Accept: application/json header)
    # https://github.com/lepture/authlib/blob/master/authlib/oauth2/client.py#L154
    try:
        token_response = oauth.sof.authorize_access_token(_format='json')
    except requests.exceptions.HTTPError as http_err:
        # Log request details
        req = http_err.response.request
        current_app.logger.debug("HTTPError occurred getting access token")
        current_app.logger.debug(f"Request URL: {req.url}")
        current_app.logger.debug(f"Request Method: {req.method}")
        current_app.logger.debug(f"Request Headers: {req.headers}")
        current_app.logger.debug(f"Request Body: {req.body}")
        current_app.logger.debug(f"Response Body: {http_err.response.content}")

        raise http_err

    if 'patient' not in token_response and 'launch_patient' in session:
        # keycloak doesn't package the launch context (in particular, the patient) with
        # the access_token as per SoF [spec](https://build.fhir.org/ig/HL7/smart-app-launch/en/scopes-and-launch-context.html#launch-context-arrives-with-your-access_token),
        # thus it is included as a query string parameter on /launch (and captured therein in the session)
        # in such a case, push the patient into token_response for consistent use elsewhere
        token_response['patient'] = session['launch_patient']

    if 'patient' not in token_response:
        return "patient not defined in launch context; can't continue", 422

    extracted_id_token = extract_payload(token_response.get('id_token'))

    # fhirUser: standard claim in SoF, points to the specific FHIR
    # resource representing the authenticated user
    session['user'] = extracted_id_token.get('fhirUser', "fhirUser not in JWT")
    if not extracted_id_token.get('fhirUser') and extracted_id_token.get('preferred_username'):
        # support keycloak claim, where a FHIR resource representing auth user may not exist
        session['user'] = extracted_id_token.get('preferred_username')

    if 'patient' in token_response:
        session['subject'] = 'Patient/{}'.format(token_response['patient'])

    iss = session['iss']
    current_app.logger.debug('iss from session: %s', iss)

    session['token_response'] = token_response

    frontend_url = current_app.config['LAUNCH_DEST']

    current_app.logger.debug('redirecting to frontend app: %s', frontend_url)
    audit_entry("launch")
    return redirect(frontend_url)


@blueprint.route('/auth-info')
@cross_origin(allow_headers=PROXY_HEADERS)
def auth_info():
    token_response = session['token_response']
    iss = session['iss']
    session_id = request.cookies.get(current_app.config['SESSION_COOKIE_NAME'])
    return {
        # debugging
        'token_data': token_response,

        "fakeTokenResponse": {
            "access_token": token_response['access_token'],
            "token_type": "Bearer",
        },
        "realFhirServiceUrl": iss,
        "fhirServiceUrl": url_for(
            'fhir.route_fhir',
            session_id=session_id,
            relative_path='',
            _external=True
        ),
        "patientId":token_response.get('patient'),
    }


@blueprint.route('/users/<int:user_id>')
def users(user_id):
    return {'ok': True}


@blueprint.route('/.well-known/jwks.json')
@cross_origin(allow_headers=PROXY_HEADERS)
def jwks():
    """
    JWK Set endpoint for advertising public keys
    Used for private_key_jwt client authentication method
    """
    jwk_manager = JWKManager()
    jwk_manager.get_or_create_keys()
    return jwk_manager.get_jwks()


@blueprint.before_request
def before_request_func():
    current_app.logger.debug('before_request session: %s', session)
    current_app.logger.debug('before_request authlib state present: %s','_sof_authlib_state_' in session)


@blueprint.after_request
def after_request_func(response):
    current_app.logger.debug('after_request session: %s', session)
    current_app.logger.debug('after_request authlib state present: %s','_sof_authlib_state_' in session)
    # allow requests with cookies to auth-info endpoint
    if request.path == "/auth/auth-info":
        response.headers['Access-Control-Allow-Credentials'] = 'true'

    return response
