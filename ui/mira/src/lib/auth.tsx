import { createContext, useCallback, useContext, useEffect, useState, type ReactNode } from "react"

const API_BASE = import.meta.env.VITE_API_URL || ""

export interface AuthUser {
  id: number
  username: string
  is_admin: boolean
  theme: "dark" | "light"
}

interface AuthContextType {
  user: AuthUser | null
  loading: boolean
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

export function AuthProvider({ children }: { children: ReactNode }) {
  const [user, setUser] = useState<AuthUser | null>(null)
  const [loading, setLoading] = useState(true)

  useEffect(() => {
    fetch(`${API_BASE}/api/auth/me`, { credentials: "include" })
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
      .finally(() => setLoading(false))
  }, [])

  const signIn = useCallback(async (route: string, body: object): Promise<string | null> => {
    const res = await fetch(`${API_BASE}/api/auth/${route}`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      credentials: "include",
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
    await fetch(`${API_BASE}/api/auth/logout`, {
      method: "POST",
      credentials: "include",
    })
    setUser(null)
  }

  return (
    <AuthContext.Provider value={{ user, loading, login, loginWithGoogle, logout }}>
      {children}
    </AuthContext.Provider>
  )
}

export function useAuth() {
  const ctx = useContext(AuthContext)
  if (!ctx) throw new Error("useAuth must be used within AuthProvider")
  return ctx
}
