let unauthorizedHandler: (() => void) | null = null

export function setUnauthorizedHandler(handler: (() => void) | null) {
  unauthorizedHandler = handler
}

export const csrf = (): string => {
  const match = document.cookie.split("; ").find(row => row.startsWith("oa_csrf="))
  return match ? match.slice("oa_csrf=".length) : ""
}

async function request<T>(
  path: string,
  options: { method: string; body?: unknown; signal?: AbortSignal; defaultError: string },
): Promise<T> {
  const headers: Record<string, string> = { Accept: "application/json" }
  if (options.method !== "GET" && options.method !== "HEAD") {
    headers["x-csrf-token"] = csrf()
  }
  const hasBody = options.body !== undefined
  if (hasBody) {
    headers["Content-Type"] = "application/json"
  }
  const response = await fetch(path, {
    method: options.method,
    headers,
    body: hasBody ? JSON.stringify(options.body) : undefined,
    signal: options.signal,
  })
  if (response.status === 401) {
    unauthorizedHandler?.()
    throw new Error("本地会话已过期，请重新登录")
  }
  const text = await response.text()
  if (!response.ok) {
    let detail = ""
    try {
      const parsed = JSON.parse(text) as { detail?: unknown }
      if (typeof parsed.detail === "string") detail = parsed.detail
    } catch {
      /* plain text fallback */
    }
    throw new Error(detail || `${options.defaultError} (${response.status})`)
  }
  if (response.status === 204 || !text.trim()) {
    return undefined as unknown as T
  }
  try {
    return JSON.parse(text) as T
  } catch {
    if (text.trimStart().startsWith("<")) {
      throw new Error("后端返回了网页而非接口数据，可能是后端版本未更新，请重启 oaradar-web 服务后重试")
    }
    throw new Error("服务返回了非 JSON 内容，请刷新服务")
  }
}

export function api<T>(path: string, signal?: AbortSignal): Promise<T> {
  return request<T>(path, { method: "GET", signal, defaultError: "请求失败" })
}

export function postApi<T>(path: string, body?: unknown, signal?: AbortSignal): Promise<T> {
  return request<T>(path, { method: "POST", body, signal, defaultError: "操作失败" })
}

export function patchApi<T>(path: string, body: unknown, signal?: AbortSignal): Promise<T> {
  return request<T>(path, { method: "PATCH", body, signal, defaultError: "保存失败" })
}

export function putApi<T>(path: string, body: unknown, signal?: AbortSignal): Promise<T> {
  return request<T>(path, { method: "PUT", body, signal, defaultError: "操作失败" })
}

export function deleteApi<T>(path: string, signal?: AbortSignal): Promise<T> {
  return request<T>(path, { method: "DELETE", signal, defaultError: "操作失败" })
}
