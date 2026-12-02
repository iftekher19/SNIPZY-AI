import test from 'node:test';
import assert from 'node:assert/strict';

import { isJsonBody, jsonRequestInit } from '../src/lib/jsonRequest.js';

test('an object body is serialized exactly once and declared as JSON', () => {
  const init = jsonRequestInit({ method: 'PUT', body: { status: 'APPROVED' } });
  assert.equal(init.body, '{"status":"APPROVED"}');
  assert.equal(new Headers(init.headers).get('Content-Type'), 'application/json');
});

test('the serialized body is a JSON object, not a JSON string (no double encoding)', () => {
  const init = jsonRequestInit({ method: 'PUT', body: { status: 'REJECTED' } });
  const parsed = JSON.parse(init.body);
  assert.equal(typeof parsed, 'object');
  assert.deepEqual(parsed, { status: 'REJECTED' });
});

test('an already-serialized string body is not serialized again', () => {
  const init = jsonRequestInit({ method: 'POST', body: JSON.stringify({ a: 1 }) });
  assert.equal(init.body, '{"a":1}');
  assert.equal(new Headers(init.headers).get('Content-Type'), 'application/json');
});

test('no body leaves headers untouched', () => {
  const init = jsonRequestInit({ method: 'GET' });
  assert.equal(init.body, undefined);
  assert.equal(new Headers(init.headers).get('Content-Type'), null);
});

test('a caller-provided Content-Type is preserved', () => {
  const init = jsonRequestInit({
    method: 'POST',
    headers: { 'Content-Type': 'application/json; charset=utf-8' },
    body: { a: 1 },
  });
  assert.equal(new Headers(init.headers).get('Content-Type'), 'application/json; charset=utf-8');
});

test('FormData bodies are passed through and not declared as JSON', () => {
  const form = new FormData();
  form.append('file', 'x');
  assert.equal(isJsonBody(form), false);
  const init = jsonRequestInit({ method: 'POST', body: form });
  assert.equal(init.body, form);
  assert.equal(new Headers(init.headers).get('Content-Type'), null);
});

test('URLSearchParams bodies are passed through and not declared as JSON', () => {
  const params = new URLSearchParams({ a: '1' });
  assert.equal(isJsonBody(params), false);
  const init = jsonRequestInit({ method: 'POST', body: params });
  assert.equal(init.body, params);
  assert.equal(new Headers(init.headers).get('Content-Type'), null);
});

test('the original options object is not mutated', () => {
  const options = { method: 'PUT', body: { status: 'APPROVED' }, headers: { 'X-Trace': '1' } };
  jsonRequestInit(options);
  assert.deepEqual(options.body, { status: 'APPROVED' });
  assert.deepEqual(options.headers, { 'X-Trace': '1' });
});
