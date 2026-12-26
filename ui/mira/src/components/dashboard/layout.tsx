import {
  ChevronRight,
  ChevronsUpDown,
  KeyRound,
  LogOut,
  Moon,
  Settings,
  Sun,
} from "lucide-react"
import { useEffect, useState } from "react"
import { NavLink, Outlet, useLocation, useNavigate } from "react-router"

import { useTheme } from "@/components/theme-provider"
import { api } from "@/lib/api"
import { apiFetch } from "@/lib/api/http"
import { useAuth } from "@/lib/auth"
import { workKeyLabel } from "@/lib/decision-links"
import { useAsync } from "@/lib/hooks"

import {
  dashboardItem,
  isDetailPath,
  navGroups,
  type NavItem,
} from "./nav"

import {
  Breadcrumb,
  BreadcrumbItem,
  BreadcrumbLink,
  BreadcrumbList,
  BreadcrumbPage,
  BreadcrumbSeparator,
} from "@/components/ui/breadcrumb"
import {
  Collapsible,
  CollapsibleContent,
  CollapsibleTrigger,
} from "@/components/ui/collapsible"
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuSeparator,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu"
import {
  Sidebar,
  SidebarContent,
  SidebarFooter,
  SidebarGroup,
  SidebarGroupContent,
  SidebarGroupLabel,
  SidebarHeader,
  SidebarInset,
  SidebarMenu,
  SidebarMenuButton,
  SidebarMenuItem,
  SidebarMenuSub,
  SidebarMenuSubButton,
  SidebarMenuSubItem,
  SidebarProvider,
  SidebarRail,
  SidebarTrigger,
} from "@/components/ui/sidebar"
import { UserAvatar } from "@/components/ui/user-avatar"

import { ProductMenu } from "./product-menu"

// Settings is rendered as a collapsible group with these children rather than
// a flat nav item. Members see only their own Agent Settings.
const settingsSubItems = [
  { to: "/settings/models", label: "Models", adminOnly: true },
  { to: "/settings/review", label: "Review", adminOnly: true },
  { to: "/settings/webhooks", label: "Webhooks", adminOnly: true },
  { to: "/settings/agents", label: "Agent Settings", adminOnly: false },
]

const PAGE_LABELS: Record<string, string> = {
  activity: "Activity",
  repos: "Repositories",
  contributors: "Reviewers",
  packages: "Packages",
  vulnerabilities: "Vulnerabilities",
  relationships: "Relationships",
  anchors: "Anchors",
  map: "Map",
  work: "Work",
  decisions: "Decisions",
  registry: "Registry",
  rules: "Rules",
  learnings: "Learnings",
  settings: "Settings",
  users: "Users",
  new: "New",
  edit: "Edit",
  account: "Account",
  password: "Password",
  models: "Models",
  review: "Review",
  webhooks: "Webhooks",
  agents: "Agents",
}

function AppBreadcrumb() {
  const location = useLocation()
  const pathParts = location.pathname.split("/").filter(Boolean)
  // A repository owner can itself contain slashes (GitLab nested groups).
  // Present it as one breadcrumb segment instead of generating links to
  // non-existent intermediate repository routes.
  const parts =
    pathParts[0] === "repos" && pathParts.length >= 3
      ? [
          pathParts[0]!,
          pathParts.slice(1, -1).join("/"),
          pathParts[pathParts.length - 1]!,
        ]
      : pathParts

  // The /settings/webhooks/{id} segment is an opaque id — resolve it to the
  // webhook's name so the breadcrumb reads "Webhooks / #eng-reviews", not a
  // raw uuid. Only fetches on that route ({id} is null elsewhere).
  const webhookId =
    parts[0] === "settings" &&
    parts[1] === "webhooks" &&
    parts.length === 3 &&
    parts[2] !== "new"
      ? parts[2]
      : null
  const { data: webhookData } = useAsync(
    () => (webhookId ? api.getWebhook(webhookId) : Promise.resolve(null)),
    [webhookId]
  )
  const webhookName = webhookData?.name ?? null

  if (parts.length === 0) {
    return (
      <Breadcrumb>
        <BreadcrumbList>
          <BreadcrumbItem>
            <BreadcrumbPage>Dashboard</BreadcrumbPage>
          </BreadcrumbItem>
        </BreadcrumbList>
      </Breadcrumb>
    )
  }

  const label = (part: string, i: number) => {
    if (parts[0] === "settings" && part === "agents" && i === 1) {
      return "Agent Settings"
    }
    if (parts[0] === "settings" && parts[1] === "webhooks" && i === 2) {
      if (part === "new") return "New"
      return webhookName || "Webhook"
    }
    if (parts[0] === "work" && i === 1) return workKeyLabel(decodeURIComponent(part))
    return PAGE_LABELS[part] || decodeURIComponent(part)
  }

  // /repos/{owner...}/{repo} doesn't have a real owner-only route, so the
  // complete owner namespace links back to the list with that owner filtered.
  const hrefFor = (i: number) => {
    if (parts[0] === "repos" && i === 1 && parts.length >= 3) {
      return `/repos?owner=${encodeURIComponent(parts[1])}`
    }
    return `/${parts.slice(0, i + 1).join("/")}`
  }

  return (
    <Breadcrumb>
      <BreadcrumbList>
        {parts.map((part, i) => (
          <span key={i} className="contents">
            {i > 0 && <BreadcrumbSeparator />}
            <BreadcrumbItem>
              {i === parts.length - 1 ? (
                <BreadcrumbPage>{label(part, i)}</BreadcrumbPage>
              ) : (
                <BreadcrumbLink href={hrefFor(i)}>
                  {label(part, i)}
                </BreadcrumbLink>
              )}
            </BreadcrumbItem>
          </span>
        ))}
      </BreadcrumbList>
    </Breadcrumb>
  )
}

function NavEntry({ item, className }: { item: NavItem; className: string }) {
  return (
    <SidebarMenuItem>
      <SidebarMenuButton asChild tooltip={item.label} className={className}>
        <NavLink to={item.to} end={item.to === "/"}>
          <item.icon />
          <span>{item.label}</span>
        </NavLink>
      </SidebarMenuButton>
    </SidebarMenuItem>
  )
}

export function DashboardLayout() {
  const { user } = useAuth()
  const location = useLocation()
  const onSettings = location.pathname.startsWith("/settings")

  const groups = navGroups
    .map((g) => ({
      ...g,
      items: g.items.filter((item) => !item.adminOnly || user?.is_admin),
    }))
    .filter((g) => g.items.length > 0 || (g.label === "Admin" && user))

  // Active styling keys off aria-current, which NavLink sets on the active
  // link — single source of truth, no parallel route-matching here.
  const navActive =
    "relative h-[34px] overflow-visible group-data-[collapsible=icon]:overflow-hidden rounded-md [&_svg]:text-muted-foreground px-2.5 text-[13.5px] font-medium text-sidebar-foreground aria-[current=page]:bg-nav-current aria-[current=page]:font-semibold aria-[current=page]:text-sidebar-accent-foreground aria-[current=page]:before:absolute aria-[current=page]:before:inset-y-1.5 aria-[current=page]:before:-left-2 aria-[current=page]:before:w-0.5 aria-[current=page]:before:rounded-full aria-[current=page]:before:bg-sel group-data-[collapsible=icon]:aria-[current=page]:before:left-0"

  // Fetch the running Mira version once on mount and render it next to the
  // logo. Falls back silently if the call fails (e.g. older backend without
  // the endpoint) — the chrome stays clean instead of showing "unknown".
  const [version, setVersion] = useState<string | null>(null)
  const [productUrl, setProductUrl] = useState<string | null>(null)
  useEffect(() => {
    apiFetch("/api/version")
      .then((r) => (r.ok ? r.json() : null))
      .then((data) => {
        if (data?.version) setVersion(data.version)
        if (data?.product_menu_url) setProductUrl(data.product_menu_url)
      })
      .catch(() => {})
  }, [])

  return (
    <SidebarProvider>
      <Sidebar collapsible="icon">
        <SidebarHeader className="gap-0 p-0">
          <SidebarMenu>
            <SidebarMenuItem>
              <ProductMenu otherUrl={productUrl} version={version} />
            </SidebarMenuItem>
          </SidebarMenu>
          <SidebarTrigger className="mt-1 mr-2 hidden self-end md:inline-flex group-data-[collapsible=icon]:mr-0 group-data-[collapsible=icon]:self-center" />
        </SidebarHeader>

        <SidebarContent>
          <SidebarGroup className="px-2">
            <SidebarGroupContent>
              <SidebarMenu>
                <NavEntry item={dashboardItem} className={navActive} />
              </SidebarMenu>
            </SidebarGroupContent>
          </SidebarGroup>
          {groups.map((group) => (
            <SidebarGroup key={group.label} className="px-2">
              <SidebarGroupLabel className="px-2.5 font-mono text-[10.5px] tracking-[.14em] uppercase">
                {group.label}
              </SidebarGroupLabel>
              <SidebarGroupContent>
                <SidebarMenu>
                  {group.items.map((item) => (
                    // Active state is driven entirely by NavLink: it sets
                    // aria-current="page" on the active link, so styling off
                    // aria-current keeps a single source of truth.
                    <NavEntry key={item.to} item={item} className={navActive} />
                  ))}
                  {group.label === "Admin" && user && (
                                  <Collapsible
                    asChild
                    defaultOpen={onSettings}
                    className="group/collapsible"
                  >
                    <SidebarMenuItem>
                      <CollapsibleTrigger asChild>
                        <SidebarMenuButton className={navActive}>
                          <Settings />
                          <span>Settings</span>
                          <ChevronRight className="ml-auto transition-transform group-data-[state=open]/collapsible:rotate-90" />
                        </SidebarMenuButton>
                      </CollapsibleTrigger>
                      <CollapsibleContent>
                        <SidebarMenuSub>
                          {settingsSubItems
                            .filter((sub) => !sub.adminOnly || user.is_admin)
                            .map((sub) => (
                              <SidebarMenuSubItem key={sub.to}>
                                <SidebarMenuSubButton
                                  asChild
                                  className={navActive}
                                >
                                  <NavLink to={sub.to}>
                                    <span>{sub.label}</span>
                                  </NavLink>
                                </SidebarMenuSubButton>
                              </SidebarMenuSubItem>
                            ))}
                        </SidebarMenuSub>
                      </CollapsibleContent>
                    </SidebarMenuItem>
                  </Collapsible>
                  )}
                </SidebarMenu>
              </SidebarGroupContent>
            </SidebarGroup>
          ))}
        </SidebarContent>

        <SidebarFooter>
          <SidebarMenu>
            <UserMenu />
          </SidebarMenu>
        </SidebarFooter>

        <SidebarRail />
      </Sidebar>

      <SidebarInset className="min-w-0">
        <header className="flex h-12 shrink-0 items-center border-b px-2 md:hidden">
          <SidebarTrigger />
          <span className="ml-2 font-mono text-sm font-semibold tracking-tight">
            kory_source
          </span>
        </header>
        <main className="flex-1 overflow-auto">
          {isDetailPath(location.pathname) && (
            <div className="px-4 pt-4 text-xs">
              <AppBreadcrumb />
            </div>
          )}
          <Outlet />
        </main>
      </SidebarInset>
    </SidebarProvider>
  )
}

function UserMenu() {
  const { user, provider, logout } = useAuth()
  const { theme, setTheme } = useTheme()
  const navigate = useNavigate()
  if (!user) return null

  const isDark =
    theme === "dark" ||
    (theme === "system" &&
      typeof window !== "undefined" &&
      window.matchMedia("(prefers-color-scheme: dark)").matches)

  const toggleTheme = () => {
    const newTheme = isDark ? "light" : "dark"
    setTheme(newTheme)
    // Persist to the user profile in the DB.
    apiFetch("/api/auth/theme", {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ theme: newTheme }),
    }).catch(() => {})
  }

  return (
    <SidebarMenuItem>
      <DropdownMenu>
        <DropdownMenuTrigger asChild>
          <SidebarMenuButton size="lg">
            <UserAvatar seed={user.username} className="size-7" />
            <span className="text-xs font-medium">{user.username}</span>
            <ChevronsUpDown className="ml-auto size-4" />
          </SidebarMenuButton>
        </DropdownMenuTrigger>
        <DropdownMenuContent side="top" align="start" className="min-w-40">
          <DropdownMenuItem
            onClick={toggleTheme}
            className="gap-2 py-1 text-xs [&_svg]:size-3.5"
          >
            {isDark ? <Sun /> : <Moon />}
            {isDark ? "Light mode" : "Dark mode"}
          </DropdownMenuItem>
          {provider !== "iap" && (
            <DropdownMenuItem
              onClick={() => navigate("/account/password")}
              className="gap-2 py-1 text-xs [&_svg]:size-3.5"
            >
              <KeyRound /> Change password
            </DropdownMenuItem>
          )}
          <DropdownMenuSeparator />
          <DropdownMenuItem
            variant="destructive"
            onClick={logout}
            className="gap-2 py-1 text-xs [&_svg]:size-3.5"
          >
            <LogOut /> Log out
          </DropdownMenuItem>
        </DropdownMenuContent>
      </DropdownMenu>
    </SidebarMenuItem>
  )
}
