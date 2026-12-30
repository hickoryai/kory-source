import {
  Activity,
  Anchor,
  BookOpen,
  Bot,
  Database,
  Gavel,
  GitFork,
  KanbanSquare,
  Landmark,
  LayoutDashboard,
  Map as MapIcon,
  Milestone,
  Package,
  ShieldAlert,
  Users,
  Users2,
} from "lucide-react"

export const dashboardItem = {
  to: "/",
  icon: LayoutDashboard,
  label: "Dashboard",
}

export type NavItem = {
  to: string
  icon: typeof LayoutDashboard
  label: string
  adminOnly?: boolean
}

// Menu groups. Dashboard stays alone above them. Settings is rendered as a
// collapsible inside the last group.
export const navGroups: { label: string; items: NavItem[] }[] = [
  {
    label: "Plan",
    items: [
      { to: "/roadmap", icon: Milestone, label: "Roadmap" },
      { to: "/map", icon: MapIcon, label: "Processes" },
      { to: "/work", icon: KanbanSquare, label: "Work" },
      { to: "/decisions", icon: Gavel, label: "Decisions" },
    ],
  },
  {
    label: "Build",
    items: [
      { to: "/agents", icon: Bot, label: "Agents" },
      { to: "/activity", icon: Activity, label: "Activity" },
      { to: "/rules", icon: BookOpen, label: "Rules" },
    ],
  },
  {
    label: "Code",
    items: [
      { to: "/repos", icon: Database, label: "Repositories" },
      { to: "/packages", icon: Package, label: "Packages" },
      { to: "/vulnerabilities", icon: ShieldAlert, label: "Vulnerabilities" },
      { to: "/relationships", icon: GitFork, label: "Relationships" },
      { to: "/anchors", icon: Anchor, label: "Anchors" },
    ],
  },
  {
    label: "Admin",
    items: [
      { to: "/registry", icon: Landmark, label: "Registry" },
      { to: "/contributors", icon: Users2, label: "Reviewers", adminOnly: true },
      { to: "/users", icon: Users, label: "Users", adminOnly: true },
    ],
  },
]

/** Pages that need a breadcrumb: two or more segments, or the learnings routes. */
export function isDetailPath(pathname: string): boolean {
  const p = pathname.split("/").filter(Boolean)
  // Learnings has no menu entry, so its breadcrumb is its only route marker.
  if (p[0] === "learnings") return true
  return p.length >= 2
}
