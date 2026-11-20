export async function api<T>(path: string): Promise<T> {
  const response = await fetch(path, { headers: { Accept: "application/json" } })
  const text = await response.text()
  if (!response.ok) throw new Error(`请求失败 (${response.status})`)
  try { return JSON.parse(text) as T } catch {
    if (text.trimStart().startsWith("<")) {
      throw new Error("后端返回了网页而非接口数据，可能是后端版本未更新，请重启 oaradar-web 服务后重试")
    }
    throw new Error("服务返回了非 JSON 内容，请刷新服务")
  }
}
export const csrf = () => document.cookie.split("; ").find(row => row.startsWith("oa_csrf="))?.split("=")[1] || ""
export async function postApi<T>(path: string, body?: unknown): Promise<T> {
  const response = await fetch(path, {
    method: "POST",
    headers: { "x-csrf-token": csrf(), ...(body ? { "Content-Type": "application/json" } : {}) },
    body: body ? JSON.stringify(body) : undefined,
  })
  const text = await response.text()
  if (!response.ok) {
    let detail = text
    try { const parsed = JSON.parse(text); detail = typeof parsed.detail === "string" ? parsed.detail : `操作失败 (${response.status})` } catch { /* plain text fallback */ }
    throw new Error(detail || `操作失败 (${response.status})`)
  }
  try { return JSON.parse(text) as T } catch { return undefined as unknown as T }
}
export async function patchApi<T>(path: string, body: unknown): Promise<T> {
  const response = await fetch(path, { method: "PATCH", headers: { "x-csrf-token": csrf(), "Content-Type": "application/json" }, body: JSON.stringify(body) })
  const data = await response.json()
  if (!response.ok) throw new Error(typeof data.detail === "string" ? data.detail : `保存失败 (${response.status})`)
  return data as T
}
export async function putApi<T>(path: string, body: unknown): Promise<T> {
  const response = await fetch(path, {
    method: "PUT",
    headers: { "x-csrf-token": csrf(), "Content-Type": "application/json" },
    body: JSON.stringify(body),
  })
  const text = await response.text()
  if (!response.ok) {
    let detail = text
    try { const parsed = JSON.parse(text); detail = typeof parsed.detail === "string" ? parsed.detail : `操作失败 (${response.status})` } catch { /* plain text fallback */ }
    throw new Error(detail || `操作失败 (${response.status})`)
  }
  try { return JSON.parse(text) as T } catch { return undefined as unknown as T }
}
export async function deleteApi<T>(path: string): Promise<T> {
  const response = await fetch(path, { method: "DELETE", headers: { "x-csrf-token": csrf() } })
  const text = await response.text()
  if (!response.ok) {
    let detail = text
    try { const parsed = JSON.parse(text); detail = typeof parsed.detail === "string" ? parsed.detail : `操作失败 (${response.status})` } catch { /* plain text fallback */ }
    throw new Error(detail || `操作失败 (${response.status})`)
  }
  try { return JSON.parse(text) as T } catch { return undefined as unknown as T }
}
