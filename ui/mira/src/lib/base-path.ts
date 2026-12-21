// Optional deployment prefix, such as "/source". The server injects it into
// index.html as `window.__BASE_PATH__`; it is "" when Kory Source is served at
// the root.

declare global {
  interface Window {
    __BASE_PATH__?: string
  }
}

export const BASE_PATH = (typeof window !== "undefined" && window.__BASE_PATH__) || ""

/** Prefix an absolute in-app path ("/login") with the deployment base path. */
export function withBase(path: string): string {
  return `${BASE_PATH}${path}`
}
