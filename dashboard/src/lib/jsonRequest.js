// JSON request bodies, serialized exactly once.
//
// FastAPI only parses a request body as JSON when the request says it is JSON.
// A JSON-looking body sent without Content-Type reaches the Pydantic model as
// the raw string, which fails with "Input should be a valid dictionary or
// object to extract fields from" and an `input` that looks double-encoded.
// So: serialize a plain object body here, and always declare the type.

const NON_JSON_BODIES = ['FormData', 'Blob', 'ArrayBuffer', 'URLSearchParams', 'ReadableStream'];

export function isJsonBody(body) {
  if (body === null || typeof body !== 'object') return false;
  return !NON_JSON_BODIES.some((name) => {
    const ctor = globalThis[name];
    return typeof ctor === 'function' && body instanceof ctor;
  });
}

export function jsonRequestInit(options = {}) {
  const init = { ...options };
  const objectBody = isJsonBody(init.body);
  // A caller that serialized its own body passes a string: leave it alone.
  if (objectBody) init.body = JSON.stringify(init.body);

  const headers = new Headers(init.headers || {});
  // Only JSON bodies get the JSON type: FormData and the like must be free to
  // set their own Content-Type (a multipart boundary, for example).
  const jsonBody = objectBody || typeof init.body === 'string';
  if (jsonBody && !headers.has('Content-Type')) {
    headers.set('Content-Type', 'application/json');
  }
  init.headers = headers;
  return init;
}
