/**
 * 2026-12-07: a credential broker's 403 "is not authorized to assume role"
 * was shown as "Authentication Required" with "run mwinit" and a Retry
 * button.  The backend now tags it authorization_error
 * (app/utils/infra_errors.py).  chatApi classifies errors by keyword in
 * three places, and the broker's text contains "credentials", so the tag
 * must be read ahead of each (showError and the classifiers are not
 * exported; their order is pinned by source, as in
 * chatApiInstallationChanged.test.ts).
 */
import * as fs from 'fs';
import * as path from 'path';
import {
    authorizationErrorDetail, isAuthorizationDeniedError, renderAuthorizationDeniedBanner,
} from '../../utils/authorizationDeniedBanner';

const SRC = fs.readFileSync(path.join(__dirname, '..', 'chatApi.ts'), 'utf-8');

const MESSAGE =
    'Authenticated as alice@IDP.EXAMPLE.COM, but not authorized to assume role ' +
    'arn:aws:iam::111122223333:role/model-user.\n\nThis is an access-grant problem, not an expired credential: ' +
    'signing in\nagain will not help.\n\nRequest ID: 18a82a43-0000-4000-8000-0123456789ab';
const RAW = 'Error when retrieving credentials from custom-process: ... Status 403 ... is not authorized to assume role arn:aws:iam::111122223333:role/model-user';
const FRAME = {
    type: 'error', error: 'authorization_error', error_type: 'authorization_error',
    content: MESSAGE, detail: RAW, can_retry: false,
};

describe('authorization_error frames', () => {
    it('are recognised by tag, and by text when the tag is lost', () => {
        expect(isAuthorizationDeniedError('anything', 'authorization_error')).toBe(true);
        expect(isAuthorizationDeniedError(MESSAGE, 'unknown_error')).toBe(true);
        expect(isAuthorizationDeniedError(RAW, undefined)).toBe(true);
    });

    it('do not claim an expired credential, a network drop or a model access denial', () => {
        expect(isAuthorizationDeniedError("AWS credentials have expired. Run 'mwinit'.", 'authentication_error')).toBe(false);
        expect(isAuthorizationDeniedError('did not redirect. Status code: 401.You may need to authenticate by running mwinit.', undefined)).toBe(false);
        expect(isAuthorizationDeniedError('User is not authorized to perform: bedrock:InvokeModel', undefined)).toBe(false);
    });

    it('carry the server message, not the tag, as their detail', () => {
        expect(authorizationErrorDetail(FRAME)).toBe(MESSAGE);
        expect(authorizationErrorDetail({ error: 'authorization_error', detail: RAW })).toBe(RAW);
        expect(authorizationErrorDetail({ error_type: 'authentication_error', content: 'x' })).toBeNull();
        expect(authorizationErrorDetail(null)).toBeNull();
    });

    it('render a banner with the message and no Retry button', () => {
        const html = renderAuthorizationDeniedBanner('role &lt;x&gt;<br>Request ID: abc');
        expect(html).toContain('Access not granted');
        expect(html).toContain('role &lt;x&gt;<br>Request ID: abc');
        expect(html).not.toMatch(/retry-button|Authentication Required/);
    });
});

describe('chatApi reads the tag ahead of its credential keyword checks', () => {
    const before = (needle: string, later: string, from = 0) => {
        const at = SRC.indexOf(needle, from);
        expect(at).toBeGreaterThan(-1);
        const next = SRC.indexOf(later, at);
        expect(next).toBeGreaterThan(at);
        return at;
    };

    it('in extractErrorFromSSE', () => {
        const fn = SRC.indexOf('function extractErrorFromSSE');
        before('const authzDetail = authorizationErrorDetail(parsed);', "parsed.error_type === 'authentication_error'", fn);
    });

    it('in extractErrorFromNestedOps', () => {
        const fn = SRC.indexOf('function extractErrorFromNestedOps');
        before('const nestedAuthzDetail = authorizationErrorDetail(data);', "data.error_type === 'authentication_error'", fn);
    });

    it('in the stream handler', () => {
        before('} else if (authorizationErrorDetail(jsonData)) {', "jsonData.error_type === 'authentication_error'");
    });

    it('and showError picks the banner before the credentials banner', () => {
        const fn = SRC.indexOf('function showError');
        const at = before('if (isAuthorizationDeniedError(errorDetail, errorType)) {', 'const isAuthError =', fn);
        expect(SRC.indexOf('isInstallationChangedError(errorDetail, errorType)', fn)).toBeLessThan(at);
    });
});
