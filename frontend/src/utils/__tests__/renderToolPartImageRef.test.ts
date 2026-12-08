/**
 * A rendered image saved on the server is shown by URL; its bytes are not
 * in the message text (app/utils/image_store.py).
 *
 * Flight reports of 2026-12-07: one turn's text reached 102 MB of inline
 * images and the tab died.
 */
import { imageRefUrl, renderToolPart, toolPartFromEvent } from '../renderToolPart';
import { sanitizeModelHtml } from '../domSanitize';

const URL = '/api/chat-images/3f2a-conv_1/img-0123456789abcdef?size=view';
const event = (extra: Record<string, unknown>) => ({
  tool_id: 'i1', tool_name: 'render_diagram', result: 'ok', ...extra,
});
const display = (extra: Record<string, unknown>) =>
  renderToolPart(toolPartFromEvent(event(extra), new Map()), 'x\n\n').display;

describe('an image shown by reference', () => {
  it('puts the URL in the tag, and no image bytes in the text', () => {
    const out = display({ image_ref: { id: 'img-0123456789abcdef', url: URL } });
    expect(out).toContain(`<img src="${URL}" alt="Rendered diagram"`);
    expect(out).not.toContain('data:image');
    expect(out.length).toBeLessThan(600);
  });

  it('is preferred over an inline copy sent with it', () => {
    const out = display({
      image_ref: { id: 'img-0123456789abcdef', url: URL },
      image_data: 'data:image/png;base64,AAAA',
    });
    expect(out).toContain(URL);
    expect(out).not.toContain('data:image');
  });

  it('an inline image is still shown when there is no reference', () => {
    expect(display({ image_data: 'data:image/png;base64,AAAA' }))
      .toContain('<img src="data:image/png;base64,AAAA"');
  });

  it('accepts only the store\'s URL shape', () => {
    expect(imageRefUrl({ url: URL })).toBe(URL);
    for (const bad of ['https://evil.example/x.png', `${URL}" onerror="alert(1)`,
      '/api/chat-images/../secrets/img-0123456789abcdef?size=view',
      '/api/chat-images/c/img-xyz?size=view', '', undefined, null, 7]) {
      expect(imageRefUrl({ url: bad })).toBeUndefined();
    }
    expect(display({ image_ref: { url: 'javascript:alert(1)' } })).not.toContain('<img');
  });

  it('survives the sanitizer the chat renders through', () => {
    expect(sanitizeModelHtml(`<img src="${URL}" alt="Rendered diagram" />`)).toContain(`src="${URL}"`);
  });
});
