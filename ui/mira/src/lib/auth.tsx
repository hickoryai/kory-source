import { createContext, useCallback, useContext, useEffect, useState, type ReactNode } from "react"

import { apiFetch, leaveForIapSignOut, loadAuthConfig, type AuthConfig } from "@/lib/api/http"

export interface AuthUser {
  id: number
  username: string
  is_admin: boolean
  theme: "dark" | "light"
}

interface AuthContextType {
  user: AuthUser | null
  loading: boolean
  /** The deployment's sign-in provider, once known. */
  provider: AuthConfig["provider"] | null
  login: (username: string, password: string) => Promise<string | null>
  loginWithGoogle: (credential: string, nonce: string) => Promise<string | null>
  logout: () => Promise<void>
}

const AuthContext = createContext<AuthContextType | null>(null)

function applyTheme(theme: string) {
  // Sync with the ThemeProvider by setting localStorage + class
  localStorage.setItem("theme", theme)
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
  const [provider, setProvider] = useState<AuthConfig["provider"] | null>(null)

  useEffect(() => {
    void loadAuthConfig().then((config) => setProvider(config.provider))
    apiFetch("/api/auth/me")
      .then((res) => {
        if (res.ok) return res.json()
        return null
      })
      .then((data) => {
        if (data && data.id) {
          setUser(data)
          applyTheme(data.theme)
        }
      })
      .catch(() => {})
      .finally(() => setLoading(false))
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
    const res = await apiFetch("/api/auth/logout", { method: "POST" }, { handle401: false })
    // An expired IAP session cannot reach the server. Reloading would renew it
    // and sign the person back in, so go straight to IAP's sign-out.
    if (res.status === 401 && (await loadAuthConfig()).provider === "iap") {
      leaveForIapSignOut()
      return
    }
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
    <AuthContext.Provider value={{ user, loading, provider, login, loginWithGoogle, logout }}>
      {children}
    </AuthContext.Provider>
  )
}

export function useAuth() {
  const ctx = useContext(AuthContext)
  if (!ctx) throw new Error("useAuth must be used within AuthProvider")
  return ctx
}
