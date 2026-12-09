/**
 * Banner for a credential fetch that was refused a role: the identity was
 * accepted, the role was not granted (app/utils/infra_errors.py,
 * authorization_denial).  Until 2026-12-07 this was shown as
 * "Authentication Required" with "run mwinit" and a Retry button, because
 * the broker's text contains the word "credentials".  Signing in again and
 * retrying cannot fix a missing grant, so this banner has no Retry button.
 */

/** Backend tag, plus the message text in case the tag is lost on the way. */
export function isAuthorizationDeniedError(errorDetail: string, errorType?: string): boolean {
    return errorType === 'authorization_error' ||
        /not authorized to (?:assume|perform: sts:AssumeRole)/i.test(errorDetail || '');
}

/** The server's message for an authorization_error frame, or null. */
export function authorizationErrorDetail(frame: any): string | null {
    if (!frame || (frame.error_type !== 'authorization_error' && frame.error !== 'authorization_error')) {
        return null;
    }
    for (const text of [frame.content, frame.detail]) {
        if (typeof text === 'string' && text) return text;
    }
    return 'Not authorized to assume the configured role.';
}

/** @param safeDetailHtml  the server text, already escaped and with newlines as <br> */
export function renderAuthorizationDeniedBanner(safeDetailHtml: string): string {
    return `<div class="authorization-denied-banner" style="margin: 16px 0; padding: 16px 20px; background: var(--auth-error-bg, linear-gradient(135deg, #fff2f0 0%, #fff7f0 100%)); border: 1px solid var(--auth-error-border, #ffccc7); border-left: 4px solid var(--auth-error-accent, #ff4d4f); border-radius: 6px; color: var(--auth-error-text, #434343);">
<div style="display: flex; align-items: center; gap: 10px; margin-bottom: 12px;">
<span style="font-size: 24px;">⛔</span>
<span style="font-size: 16px; font-weight: 600; color: var(--auth-error-heading, #cf1322);">Access not granted</span>
</div>
<div style="font-size: 14px; line-height: 1.6;">
${safeDetailHtml}
</div>
<div style="font-size: 13px; margin-top: 10px; color: var(--auth-error-muted, #8c8c8c);">Retrying will fail the same way until the grant is fixed.</div>
</div>`;
}
