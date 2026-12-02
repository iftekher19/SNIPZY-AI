import test from 'node:test';
import assert from 'node:assert/strict';

// Test the extractDetail logic that apiJson uses to surface server error messages.
// FastAPI 422 validation errors arrive as a list of error objects, not a string.
// Before the fix, apiJson only extracted string detail, so the UI showed a generic
// "Could not save clip review. Try again." for validation failures.

function extractDetail(text) {
  let detail = '';
  try {
    const d = JSON.parse(text).detail;
    if (Array.isArray(d)) {
      detail = d.map((e) => {
        const msg = e.msg || e.message || '';
        const loc = Array.isArray(e.loc) ? e.loc.join('.') : '';
        return loc ? `${loc}: ${msg}` : msg;
      }).join('; ');
    } else if (typeof d === 'string') {
      detail = d;
    }
  } catch (_) { /* not JSON — leave detail empty */ }
  return detail;
}

test('extractDetail surfaces 422 validation errors as a readable string', () => {
  const body = JSON.stringify({
    detail: [
      { type: 'int_parsing', loc: ['path', 'clip_index'], msg: 'Input should be a valid integer', input: 'undefined' },
      { type: 'value_error', loc: ['body', 'status'], msg: 'Value error, unexpected value' },
    ],
  });
  const detail = extractDetail(body);
  assert.equal(detail, 'path.clip_index: Input should be a valid integer; body.status: Value error, unexpected value');
});

test('extractDetail returns a single string detail unchanged', () => {
  const body = JSON.stringify({ detail: 'Rendered clip not found' });
  assert.equal(extractDetail(body), 'Rendered clip not found');
});

test('extractDetail returns empty for non-JSON responses', () => {
  assert.equal(extractDetail('<html><body>500</body></html>'), '');
});

test('extractDetail returns empty for JSON without detail', () => {
  assert.equal(extractDetail(JSON.stringify({ error: 'something' })), '');
});

test('extractDetail handles error objects with message instead of msg', () => {
  const body = JSON.stringify({
    detail: [{ type: 'value_error', loc: ['body'], message: 'not a valid choice' }],
  });
  assert.equal(extractDetail(body), 'body: not a valid choice');
});
