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
import { leaveForIapSignOut, loadAuthConfig, type AuthConfig } from "@/lib/api/http"
import { useAuth } from "@/lib/auth"
import { withBase } from "@/lib/base-path"
import {
  consumeSharedCredential,
  loadGoogleIdentity,
  requestGoogleNonce,
  sharedGoogleLoginUrl,
} from "@/lib/google-login"
import { useDocumentTitle } from "@/lib/hooks"

export function LoginPage() {
  useDocumentTitle("Sign in")
  const { user, loading, login, loginWithGoogle } = useAuth()
  const pendingCredential = useRef<ReturnType<typeof consumeSharedCredential> | null>(null)
  const resumed = useRef(false)
  const [config, setConfig] = useState<AuthConfig>()
  const [username, setUsername] = useState("")
  const [password, setPassword] = useState("")
  const [error, setError] = useState<string | null>(null)
  const [submitting, setSubmitting] = useState(false)

  const submitGoogle = useCallback(async (credential: string, nonce: string) => {
    setError(null)
    setSubmitting(true)
    try {
      setError(await loginWithGoogle(credential, nonce))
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
    if (incoming?.credential && incoming.nonce && config.google_login_url) {
      void submitGoogle(incoming.credential, incoming.nonce)
    } else if (incoming?.invalid) {
      setError("Start Google sign-in again from this page.")
    }
  }, [config, loading, submitGoogle, user])

  useEffect(() => {
    let active = true
    void loadAuthConfig().then((loaded) => {
      if (active) setConfig(loaded)
    })
    return () => {
      active = false
    }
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
  const startSharedLogin = async () => {
    if (!loginUrl) return
    try {
      window.location.assign(await sharedGoogleLoginUrl(loginUrl))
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
          <img src={withBase("/kory-cream.svg")} alt="" className="mx-auto mb-2 hidden h-10 w-10 dark:block" />
          <img src={withBase("/kory-green.svg")} alt="" className="mx-auto mb-2 h-10 w-10 dark:hidden" />
          <CardTitle className="text-xl">Sign in to Kory Source</CardTitle>
        </CardHeader>
        <CardContent>
          {!config.configured ? (
            <p role="alert" className="text-center text-sm text-destructive">
              Sign-in is unavailable. Contact your administrator.
            </p>
          ) : config.provider === "iap" ? (
            // Identity-Aware Proxy signs people in before they reach this
            // page, so there is no second sign-in here. Reaching it means the
            // proxy's sign-in did not arrive or its account was refused. IAP's
            // sign-out lets the person choose an account again.
            <div className="space-y-4 text-center">
              <p role="alert" className="text-sm text-muted-foreground">
                Your Google sign-in could not be confirmed.
              </p>
              <Button className="w-full" onClick={() => leaveForIapSignOut()}>
                Try again
              </Button>
            </div>
          ) : config.provider === "google" ? (
            <div className="space-y-4">
              {error && <p role="alert" className="text-sm text-destructive">{error}</p>}
              {submitting ? (
                <p role="status" className="text-sm text-muted-foreground">Signing in...</p>
              ) : loginUrl ? (
                <Button className="w-full" onClick={() => void startSharedLogin()}>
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
  onCredential: (credential: string, nonce: string) => void
}) {
  const target = useRef<HTMLDivElement>(null)
  const [unavailable, setUnavailable] = useState(false)
  // Each nonce signs in once, so every attempt renders with a fresh one.
  const [attempt, setAttempt] = useState(0)

  useEffect(() => {
    const container = target.current
    if (!container) return
    let active = true
    Promise.all([loadGoogleIdentity(), requestGoogleNonce()])
      .then(([google, nonce]) => {
        if (!active) return
        google.initialize({
          client_id: clientId,
          nonce,
          callback: ({ credential }) => {
            if (!active) return
            onCredential(credential, nonce)
            setAttempt((n) => n + 1)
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
  }, [attempt, clientId, onCredential])

  return unavailable ? (
    <p role="alert" className="text-sm text-destructive">Google sign-in is unavailable.</p>
  ) : <div className="flex justify-center" ref={target} />
}
