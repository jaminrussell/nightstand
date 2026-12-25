/** Fetch with one error type. Cookies carry the session. */

export type ErrorKind = 'network' | 'http' | 'contract'

export class ApiError extends Error {
  readonly kind: ErrorKind
  readonly status: number
  readonly code: string | null
  readonly retryable: boolean
  readonly details: Record<string, unknown>

  constructor(init: {
    kind: ErrorKind; message: string; status?: number; code?: string | null
    retryable?: boolean; details?: Record<string, unknown>
  }) {
    super(init.message)
    this.name = 'ApiError'
    this.kind = init.kind
    this.status = init.status ?? 0
    this.code = init.code ?? null
    this.retryable = init.retryable ?? false
    this.details = init.details ?? {}
  }
}

let onUnauthorized: () => void = () => {}
/** The router sets this, so that a 401 from any call leads to the sign-in page. */
export function setUnauthorizedHandler(handler: () => void) {
  onUnauthorized = handler
}

/** Builds an ApiError from a status and a parsed body: `{error: {code, message, retryable, details}}`. */
export function errorFrom(status: number, body: unknown): ApiError {
  const error = (body as { error?: Record<string, unknown> } | null)?.error
  return new ApiError({
    kind: 'http',
    status,
    code: typeof error?.code === 'string' ? error.code : null,
    message: typeof error?.message === 'string' ? error.message : 'Nightstand had a problem.',
    retryable: typeof error?.retryable === 'boolean' ? error.retryable : status >= 500,
    details: error?.details && typeof error.details === 'object' ? (error.details as Record<string, unknown>) : {},
  })
}

export const networkError = () => new ApiError({ kind: 'network', message: "Can't reach Nightstand.", retryable: true })

export function reportStatus(status: number) {
  if (status === 401) onUnauthorized()
}

type Options = {
  method?: 'GET' | 'POST' | 'PUT' | 'PATCH' | 'DELETE'
  json?: unknown
  signal?: AbortSignal
  /** The sign-in form shows its own 401. */
  ignoreUnauthorized?: boolean
}

export async function request<T>(path: string, parse: (body: unknown) => T, options: Options = {}): Promise<T> {
  const { method = 'GET', json, signal, ignoreUnauthorized } = options
  let response: Response
  try {
    response = await fetch(path, {
      method,
      signal,
      credentials: 'same-origin',
      headers: { Accept: 'application/json', ...(json === undefined ? {} : { 'Content-Type': 'application/json' }) },
      body: json === undefined ? undefined : JSON.stringify(json),
    })
  } catch (error) {
    if (signal?.aborted) throw error
    throw networkError()
  }
  const text = await response.text().catch(() => '')
  let body: unknown = null
  let isJson = text === ''
  if (text) {
    try {
      body = JSON.parse(text)
      isJson = true
    } catch {
      /* A proxy error page is not JSON. */
    }
  }
  if (!response.ok) {
    if (!ignoreUnauthorized) reportStatus(response.status)
    // 502 to 504 come from the proxy when the server is down.
    if (!isJson && response.status >= 502 && response.status <= 504) throw networkError()
    throw errorFrom(response.status, body)
  }
  if (!isJson) throw new ApiError({ kind: 'contract', status: response.status, message: 'Nightstand sent an answer we could not read.' })
  try {
    return parse(body)
  } catch (error) {
    console.error(`API contract mismatch at ${method} ${path.split('?')[0]}`, error)
    throw new ApiError({ kind: 'contract', status: response.status, message: 'Nightstand sent an answer we could not read.' })
  }
}

export const ignoreBody = () => undefined

export function query(params: Record<string, string | number | boolean | null | undefined>): string {
  const search = new URLSearchParams()
  for (const [key, value] of Object.entries(params)) {
    if (value !== null && value !== undefined && value !== '') search.set(key, String(value))
  }
  const text = search.toString()
  return text ? `?${text}` : ''
}

export const isNetworkError = (error: unknown) => error instanceof ApiError && error.kind === 'network'
export const isNotFound = (error: unknown) => error instanceof ApiError && error.status === 404
export const messageOf = (error: unknown) =>
  error instanceof ApiError ? error.message : 'Something went wrong. Please try again.'
