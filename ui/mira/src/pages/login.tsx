import { useCallback, useEffect, useRef, useState } from "react"
import { Navigate } from "react-router"

import { Button } from "@/components/ui/button"
import {
  Card,
  CardContent,
  CardHeader,
  CardTitle,
} from "@/components/ui/card"
import { Input } from "@/components/ui/input"
import { useAuth } from "@/lib/auth"
import { consumeSharedCredential, loadGoogleIdentity, sharedGoogleLoginUrl } from "@/lib/google-login"
import { useDocumentTitle } from "@/lib/hooks"

const API_BASE = import.meta.env.VITE_API_URL || ""

type LoginConfig = {
  provider: "password" | "google" | "iap" | "unavailable"
  configured: boolean
  google_client_id?: string
  google_login_url?: string
}

export function LoginPage() {
  useDocumentTitle("Sign in")
  const { user, loading, login, loginWithGoogle } = useAuth()
  const pendingCredential = useRef<ReturnType<typeof consumeSharedCredential> | null>(null)
  const resumed = useRef(false)
  const [config, setConfig] = useState<LoginConfig>()
  const [username, setUsername] = useState("")
  const [password, setPassword] = useState("")
  const [error, setError] = useState<string | null>(null)
  const [submitting, setSubmitting] = useState(false)

  const submitGoogle = useCallback(async (credential: string) => {
    setError(null)
    setSubmitting(true)
    try {
      setError(await loginWithGoogle(credential))
    } catch {
      setError("Google sign-in is unavailable. Try again.")
    } finally {
      setSubmitting(false)
    }
  }, [loginWithGoogle])

  useEffect(() => {
    pendingCredential.current ??= consumeSharedCredential()
  }, [])

  useEffect(() => {
    if (loading || !config || resumed.current) return
    resumed.current = true
    const incoming = pendingCredential.current
    pendingCredential.current = null
    if (user || config.provider !== "google" || !config.configured) return
    if (incoming?.credential && config.google_login_url) {
      void submitGoogle(incoming.credential)
    } else if (incoming?.invalid) {
      setError("Start Google sign-in again from this page.")
    }
  }, [config, loading, submitGoogle, user])

  useEffect(() => {
    const controller = new AbortController()
    fetch(`${API_BASE}/api/auth/config`, { signal: controller.signal })
      .then((res) => {
        if (!res.ok) throw new Error("Sign-in configuration unavailable")
        return res.json()
      })
      .then(setConfig)
      .catch(() => {
        if (!controller.signal.aborted) {
          setConfig({ provider: "unavailable", configured: false })
        }
      })
    return () => controller.abort()
  }, [])

  if (user) {
    return <Navigate to="/" replace />
  }

  if (loading || !config) {
    return (
      <div className="flex min-h-screen items-center justify-center">
        <p className="text-sm text-muted-foreground">Loading...</p>
      </div>
    )
  }

  const loginUrl = config.google_login_url
  const startSharedLogin = () => {
    if (!loginUrl) return
    try {
      window.location.assign(sharedGoogleLoginUrl(loginUrl))
    } catch {
      setError("Google sign-in is unavailable. Try again.")
    }
  }

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault()
    setError(null)
    setSubmitting(true)
    try {
      setError(await login(username, password))
    } catch {
      setError("Sign-in is unavailable. Try again.")
    } finally {
      setSubmitting(false)
    }
  }

  return (
    <div className="flex min-h-screen items-center justify-center bg-background px-4">
      <Card className="w-full max-w-sm">
        <CardHeader className="text-center">
          <img src="/kory-cream.svg" alt="" className="mx-auto mb-2 hidden h-10 w-10 dark:block" />
          <img src="/kory-green.svg" alt="" className="mx-auto mb-2 h-10 w-10 dark:hidden" />
          <CardTitle className="text-xl">Sign in to Kory Source</CardTitle>
        </CardHeader>
        <CardContent>
          {!config.configured ? (
            <p role="alert" className="text-center text-sm text-destructive">
              Sign-in is unavailable. Contact your administrator.
            </p>
          ) : config.provider === "google" ? (
            <div className="space-y-4">
              {error && <p role="alert" className="text-sm text-destructive">{error}</p>}
              {submitting ? (
                <p role="status" className="text-sm text-muted-foreground">Signing in...</p>
              ) : loginUrl ? (
                <Button className="w-full" onClick={startSharedLogin}>
                  Sign in with Google
                </Button>
              ) : config.google_client_id ? (
                <GoogleSignInButton clientId={config.google_client_id} onCredential={submitGoogle} />
              ) : null}
            </div>
          ) : (
            <form onSubmit={handleSubmit} className="space-y-4">
              <Input
                aria-label="Username"
                autoComplete="username"
                placeholder="Username"
                value={username}
                onChange={(e) => setUsername(e.target.value)}
                autoFocus
              />
              <Input
                aria-label="Password"
                autoComplete="current-password"
                type="password"
                placeholder="Password"
                value={password}
                onChange={(e) => setPassword(e.target.value)}
              />
              {error && (
                <p role="alert" className="text-sm text-destructive">{error}</p>
              )}
              <Button
                type="submit"
                className="w-full"
                disabled={submitting || !username || !password}
              >
                {submitting ? "Signing in..." : "Sign in"}
              </Button>
            </form>
          )}
        </CardContent>
      </Card>
    </div>
  )
}


function GoogleSignInButton({
  clientId,
  onCredential,
}: {
  clientId: string
  onCredential: (credential: string) => void
}) {
  const target = useRef<HTMLDivElement>(null)
  const [unavailable, setUnavailable] = useState(false)

  useEffect(() => {
    const container = target.current
    if (!container) return
    let active = true
    loadGoogleIdentity()
      .then((google) => {
        if (!active) return
        google.initialize({
          client_id: clientId,
          callback: ({ credential }) => {
            if (active) onCredential(credential)
          },
        })
        google.renderButton(container, { theme: "outline", size: "large" })
      })
      .catch(() => {
        if (active) setUnavailable(true)
      })
    return () => {
      active = false
      container.replaceChildren()
    }
  }, [clientId, onCredential])

  return unavailable ? (
    <p role="alert" className="text-sm text-destructive">Google sign-in is unavailable.</p>
  ) : <div className="flex justify-center" ref={target} />
}
