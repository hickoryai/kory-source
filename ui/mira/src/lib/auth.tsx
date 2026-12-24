import { createContext, useCallback, useContext, useEffect, useState, type ReactNode } from "react"

import {
  apiFetch,
  CONFIG_NOT_FETCHED,
  leaveForIapSignOut,
  loadAuthConfig,
  type AuthConfig,
} from "@/lib/api/http"

export interface AuthUser {
  id: number
  username: string
  is_admin: boolean
  theme: "dark" | "light"
}

interface AuthContextType {
  user: AuthUser | null
  loading: boolean
  /** The deployment's sign-in settings. Known whenever `loading` is false. */
  config: AuthConfig | null
  provider: AuthConfig["provider"] | null
  login: (username: string, password: string) => Promise<string | null>
  loginWithGoogle: (credential: string, nonce: string) => Promise<string | null>
  logout: () => Promise<void>
}

// How long to wait before asking a server that did not answer again.
const SESSION_RETRY_MS = 2_000

const AuthContext = createContext<AuthContextType | null>(null)

function applyTheme(theme: string) {
  // Sync with the ThemeProvider by setting localStorage + class
  try {
    localStorage.setItem("theme", theme)
  } catch {
    // Storage can be blocked or full. The theme still applies to this page.
  }
  const root = document.documentElement
  root.classList.remove("light", "dark")
  root.classList.add(theme)
}

// FastAPI reports validation failures as a `detail` array; show text only.
function errorMessage(data: unknown): string {
  if (data && typeof data === "object") {
    const { error, detail } = data as { error?: unknown; detail?: unknown }
    if (typeof error === "string" && error) return error
    if (typeof detail === "string" && detail) return detail
  }
  return "Login failed"
}

// Compare the parsed origin, because the URL parser drops tabs and newlines
// and so reads "/<tab>/host" as another site.
function isSameSite(url: string): boolean {
  try {
    return new URL(url, window.location.href).origin === window.location.origin
  } catch {
    return false
  }
}

export function AuthProvider({ children }: { children: ReactNode }) {
  const [user, setUser] = useState<AuthUser | null>(null)
  const [loading, setLoading] = useState(true)
  const [config, setConfig] = useState<AuthConfig | null>(null)
  const provider = config?.provider ?? null

  useEffect(() => {
    let active = true
    let retry: number | undefined
    const check = async () => {
      const [res, loaded] = await Promise.all([
        apiFetch("/api/auth/me").catch(() => null),
        loadAuthConfig(),
      ])
      if (!active) return
      // Keep loading until the sign-in settings are known, because both the
      // sign-in page and Sign out depend on them. Behind IAP a server that is
      // still starting is not a refused sign-in either, and the sign-in page
      // there only offers to end the IAP session.
      const unanswered = !res || res.status >= 500
      const iap = loaded.provider === "iap" && loaded.configured
      if (loaded === CONFIG_NOT_FETCHED || (unanswered && iap)) {
        retry = window.setTimeout(() => void check(), SESSION_RETRY_MS)
        return
      }
      setConfig(loaded)
      const data = res?.ok ? await res.json().catch(() => null) : null
      if (!active) return
      if (data && data.id) {
        setUser(data)
        applyTheme(data.theme)
      }
      setLoading(false)
    }
    void check()
    return () => {
      active = false
      window.clearTimeout(retry)
    }
  }, [])

  const signIn = useCallback(async (route: string, body: object): Promise<string | null> => {
    const res = await apiFetch(`/api/auth/${route}`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    })
    const data = await res.json().catch(() => null)
    if (res.ok && data?.user) {
      setUser(data.user)
      applyTheme(data.user.theme)
      return null
    }
    return errorMessage(data)
  }, [])

  const login = (username: string, password: string) => signIn("login", { username, password })
  const loginWithGoogle = useCallback(
    (credential: string, nonce: string) => signIn("google", { credential, nonce }),
    [signIn],
  )

  const logout = async () => {
    const res = await apiFetch("/api/auth/logout", { method: "POST" }, { handle401: false }).catch(
      () => null,
    )
    // The IAP session outlives a failed sign-out, whether it expired, the
    // account was refused or the server did not answer. The next page load
    // would sign the person back in, so go straight to IAP's sign-out.
    if (!res?.ok && provider === "iap") {
      leaveForIapSignOut()
      return
    }
    // Without an answer the session may still be open, so stay signed in.
    if (!res) return
    const data: unknown = await res.json().catch(() => null)
    const redirect = (data as { redirect?: unknown } | null)?.redirect
    // Behind IAP only IAP can end the session: it clears this site's IAP
    // sign-in and shows Google's account picker on the next visit.
    if (typeof redirect === "string" && isSameSite(redirect)) {
      leaveForIapSignOut(redirect)
      return
    }
    setUser(null)
  }

  return (
    <AuthContext.Provider value={{ user, loading, config, provider, login, loginWithGoogle, logout }}>
      {children}
    </AuthContext.Provider>
  )
}

export function useAuth() {
  const ctx = useContext(AuthContext)
  if (!ctx) throw new Error("useAuth must be used within AuthProvider")
  return ctx
}
