"use client";

import {
  AlertTriangle,
  ArrowUpCircle,
  AudioLines,
  BookUser,
  ChevronLeft,
  ChevronRight,
  CircleDollarSign,
  Database,
  FileText,
  Headphones,
  Home,
  Key,
  LogOut,
  type LucideIcon,
  Megaphone,
  Newspaper,
  Phone,
  Plug,
  Settings,
  ShieldCheck,
  TrendingUp,
  UserRound,
  Users,
  Workflow,
  Wrench,
} from "lucide-react";
import Link from "next/link";
import { usePathname } from "next/navigation";
import React from "react";

import type { ProductUpdateStatus } from "@/client/types.gen";
import { BrandLogo } from "@/components/BrandLogo";
import { SidebarTeamSwitcher } from "@/components/layout/SidebarTeamSwitcher";
import { WorkspaceSwitcher } from "@/components/layout/WorkspaceSwitcher";
import ThemeToggle from "@/components/ThemeSwitcher";
import { Button } from "@/components/ui/button";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuLabel,
  DropdownMenuSeparator,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import {
  Sidebar,
  SidebarContent,
  SidebarFooter,
  SidebarGroup,
  SidebarGroupLabel,
  SidebarHeader,
  SidebarMenu,
  SidebarMenuButton,
  SidebarMenuItem,
  SidebarRail,
  SidebarTrigger,
  useSidebar,
} from "@/components/ui/sidebar";
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip";
import { useAccess } from "@/context/AccessContext";
import { useAppConfig } from "@/context/AppConfigContext";
import { useLeadForms } from "@/context/LeadFormsContext";
import { useTelephonyConfigWarnings } from "@/context/TelephonyConfigWarningsContext";
import { useLatestReleaseVersion } from "@/hooks/useLatestReleaseVersion";
import { AVAILABLE_ON_PAID_PLANS } from "@/lib/access/featureAvailability";
import { Feature, type FeatureName, Perm, type Permission } from "@/lib/access/permissions";
import { useAuth } from "@/lib/auth";
import { accountProfile } from "@/lib/auth/profile";
import { cn } from "@/lib/utils";

type SidebarNavItem = {
  title: string;
  url: string;
  icon: LucideIcon;
  showsTelephonyWarning?: boolean;
  /**
   * Workspace permission the page needs. Members without it do not see the
   * link. Configuration pages ask for the permission to change things: a
   * member who may only look gets nothing useful from a page of edit forms.
   */
  permission?: Permission | Permission[];
  feature?: FeatureName;
};

type SidebarNavSection = {
  label?: string;
  items: SidebarNavItem[];
};

const TELEPHONY_WARNING_COPY = "Action required";

const NAV_SECTIONS: SidebarNavSection[] = [
  {
    items: [
      {
        title: "Overview",
        url: "/overview",
        icon: Home,
      },
      {
        title: "What’s new",
        url: "/updates",
        icon: Newspaper,
      },
    ],
  },
  {
    label: "BUILD",
    items: [
      {
        title: "Voice Agents",
        url: "/workflow",
        permission: Perm.WORKFLOWS_READ,
        icon: Workflow,
      },
      {
        title: "Providers",
        url: "/provider-connections",
        permission: Perm.CREDENTIALS_MANAGE,
        icon: Plug,
      },
      {
        title: "Telephony",
        url: "/telephony-configurations",
        permission: Perm.TELEPHONY_MANAGE,
        icon: Phone,
        showsTelephonyWarning: true,
      },
      {
        title: "Tools",
        url: "/tools",
        permission: Perm.WORKFLOWS_READ,
        icon: Wrench,
      },
      {
        title: "Credentials",
        url: "/credentials",
        permission: Perm.CREDENTIALS_MANAGE,
        icon: ShieldCheck,
      },
      {
        title: "Files",
        url: "/files",
        permission: Perm.WORKFLOWS_READ,
        icon: Database,
      },
      {
        title: "Leads",
        url: "/leads",
        permission: [Perm.CALLS_CONTENT_READ, Perm.CAMPAIGNS_READ],
        feature: Feature.CONTACT_HUB,
        icon: BookUser,
      },
      {
        title: "Campaigns",
        url: "/campaigns",
        permission: Perm.CAMPAIGNS_READ,
        icon: Megaphone,
      },
      {
        title: "Recordings",
        url: "/recordings",
        permission: Perm.WORKFLOWS_READ,
        icon: AudioLines,
      },
      {
        title: "Developers",
        url: "/api-keys",
        permission: Perm.API_KEYS_MANAGE,
        icon: Key,
      },
    ],
  },
  {
    label: "MANAGE",
    items: [
      {
        title: "Live Calls",
        url: "/live-calls",
        permission: Perm.CALLS_LISTEN,
        feature: Feature.LIVE_CALLS,
        icon: Headphones,
      },
      {
        title: "Agent Runs",
        url: "/usage",
        permission: Perm.CALLS_READ,
        icon: TrendingUp,
      },
      {
        title: "Billing",
        url: "/billing",
        permission: Perm.BILLING_READ,
        icon: CircleDollarSign,
      },
      {
        title: "Reports",
        url: "/reports",
        permission: Perm.CALLS_READ,
        icon: FileText,
      },
      {
        title: "Workspace",
        url: "/workspace",
        icon: Users,
      },
    ],
  },
];

export function AppSidebar({ updateStatus }: { updateStatus?: ProductUpdateStatus }) {
  const pathname = usePathname();
  const { state, isMobile, setOpenMobile } = useSidebar();
  const { provider, logout, user } = useAuth();
  const { access, can, hasFeature } = useAccess();
  const { config } = useAppConfig();
  const { openHireExpert } = useLeadForms();
  const {
    telnyxMissingWebhookPublicKeyCount,
    vonageMissingSignatureSecretCount,
  } = useTelephonyConfigWarnings();
  const hasTelephonyWarning =
    telnyxMissingWebhookPublicKeyCount > 0 ||
    vonageMissingSignatureSecretCount > 0;
  const isCollapsed = !isMobile && state === "collapsed";

  // Version info from app config context
  const versionInfo = config ? { ui: config.uiVersion, api: config.apiVersion } : null;

  // Check for updates only on self-hosted (OSS) deployments — cloud is managed for the user.
  const { latest: latestRelease, isBehind, isLatest } = useLatestReleaseVersion(
    versionInfo?.ui,
    {
      enabled: config?.deploymentMode === "oss" && config.backendStatus === "reachable" && config.updatesMode === "online",
      apiVersion: versionInfo?.api,
      edition: config?.edition,
    },
  );

  // Community lists paid pages too; opening one explains where to get them.
  const isCommunity = config?.deploymentMode === "oss" && config.edition === "community";
  const isLocked = (item: SidebarNavItem) => !!item.feature && !hasFeature(item.feature);

  const isActive = (path: string) => pathname.startsWith(path);

  const navSections = NAV_SECTIONS.map((section) => ({
    ...section,
    items: section.items.filter((item) => {
      if (item.url === "/updates" && !updateStatus?.latest_id && pathname !== "/updates") return false;
      if (isLocked(item) && !isCommunity) return false;
      const { permission } = item;
      if (Array.isArray(permission)) return permission.every(can);
      return !permission || can(permission);
    }),
  })).filter((section) => section.items.length > 0);

  const handleMobileNavClick = () => {
    if (isMobile) {
      setOpenMobile(false);
    }
  };

  const renderSidebarLink = (item: SidebarNavItem) => {
    const isItemActive = isActive(item.url);
    const Icon = item.icon;
    const locked = isLocked(item);
    const showWarningDot = item.showsTelephonyWarning && hasTelephonyWarning;
    const count = item.url === "/updates" ? updateStatus?.new_count ?? 0 : 0;
    const countLabel = count === 1 ? "1 new update" : `${count} new updates`;
    const tooltip = {
      children: (
        <div className="notranslate" translate="no">
          <p>{item.title}</p>
          {count > 0 && <p>{countLabel}</p>}
          {locked && <p>{AVAILABLE_ON_PAID_PLANS}</p>}
          {showWarningDot && (
            <p className="text-amber-600 dark:text-amber-400">{TELEPHONY_WARNING_COPY}</p>
          )}
        </div>
      ),
    };
    const warningIndicator = (
      <AlertTriangle
        aria-label="Action required on a telephony configuration"
        className={cn(
          "text-amber-500",
          isCollapsed ? "absolute -right-0.5 -top-0.5 h-3 w-3" : "ml-auto h-3.5 w-3.5"
        )}
      />
    );

    return (
      <SidebarMenuButton
        asChild
        tooltip={tooltip}
        className={cn(
          "rounded-xl transition-colors hover:bg-accent hover:text-accent-foreground",
          isItemActive &&
            "bg-cta/15 font-semibold text-foreground hover:bg-cta/20 hover:text-foreground"
        )}
      >
        <Link
          href={item.url}
          aria-current={isItemActive ? "page" : undefined}
          aria-label={count > 0 ? `${item.title}, ${countLabel}` : undefined}
          onClick={handleMobileNavClick}
          className={cn("relative", isCollapsed && "justify-center")}
          translate="no"
        >
          {isItemActive && !isCollapsed && (
            <span
              className="absolute left-0 top-1/2 h-5 w-0.5 -translate-y-1/2 rounded-full bg-cta"
              aria-hidden
            />
          )}
          <Icon
            className={cn(
              "h-4 w-4 shrink-0",
              isItemActive && "text-cta drop-shadow-[0_0_6px_rgba(240,170,70,0.8)]"
            )}
          />
          <span
            className={cn("notranslate min-w-0 flex-1 truncate", isCollapsed && "sr-only")}
            translate="no"
          >
            {item.title}
          </span>
          {count > 0 && (
            <span
              aria-hidden
              className={cn(
                "rounded-full bg-cta",
                isCollapsed
                  ? "absolute right-1 top-1 size-2 ring-2 ring-sidebar"
                  : "min-w-5 px-1.5 text-center text-xs font-semibold leading-5 text-cta-foreground"
              )}
            >
              {!isCollapsed && (count > 99 ? "99+" : count)}
            </span>
          )}
          {showWarningDot && (
            isCollapsed ? (
              warningIndicator
            ) : (
              <Tooltip>
                <TooltipTrigger asChild>
                  {warningIndicator}
                </TooltipTrigger>
                <TooltipContent side="right">
                  <p>{TELEPHONY_WARNING_COPY}</p>
                </TooltipContent>
              </Tooltip>
            )
          )}
        </Link>
      </SidebarMenuButton>
    );
  };

  // Footer identity trigger: avatar initials only (no name), in a subtle
  // bordered circle. Same treatment expanded and collapsed.
  const { name, email } = accountProfile(user);
  const displayIdentity = name || email || "";
  const userInitials =
    displayIdentity
      .split(/[\s@]/)
      .filter(Boolean)
      .slice(0, 2)
      .map((s: string) => s[0]?.toUpperCase())
      .join("") || "U";

  const userChipTrigger = (
    <Button
      variant="ghost"
      size="icon"
      aria-label="Account menu"
      className="h-7 w-7 shrink-0 cursor-pointer rounded-full border border-border/80 bg-muted/40 hover:bg-muted/60"
    >
      <span className="text-xs font-medium">{userInitials}</span>
    </Button>
  );

  // "Hire an Expert" CTA, rendered INSIDE the shared footer pill next to the
  // profile icon. Expanded: label pill filling the row. Collapsed: icon-only.
  const hireExpertButton = isCollapsed ? (
    <Tooltip>
      <TooltipTrigger asChild>
        <Button
          size="icon"
          className="h-7 w-7 rounded-full"
          onClick={() => openHireExpert("sidebar")}
          aria-label="Hire an Expert"
        >
          <UserRound className="h-3.5 w-3.5" />
        </Button>
      </TooltipTrigger>
      <TooltipContent side="right">
        <p>Hire an Expert</p>
      </TooltipContent>
    </Tooltip>
  ) : (
    <Button
      size="sm"
      className="h-7 gap-1.5 rounded-full px-3 text-xs"
      onClick={() => openHireExpert("sidebar")}
    >
      <UserRound className="h-3.5 w-3.5" />
      Hire an Expert
    </Button>
  );

  return (
    <Sidebar collapsible="icon" variant="floating" className="app-sidebar-dock py-4">
      <SidebarHeader className="px-2 py-3 notranslate" translate="no">
        <div className="flex items-center justify-between">
          <div className={cn("flex items-center gap-2", isCollapsed && "hidden")}>
            <Link
              href="/"
              className="notranslate flex items-center gap-2 px-1"
              translate="no"
            >
              <BrandLogo mark className="h-6" />
              {versionInfo && (
                <span
                  className="notranslate text-xs font-normal text-muted-foreground"
                  translate="no"
                >
                  v{versionInfo.ui}
                </span>
              )}
            </Link>
            {isLatest && (
              <Tooltip>
                <TooltipTrigger asChild>
                  <span className="inline-flex items-center rounded-md border bg-emerald-50 px-1.5 py-0.5 text-[10px] font-medium leading-none text-emerald-900 dark:bg-emerald-950 dark:text-emerald-200">
                    Latest
                  </span>
                </TooltipTrigger>
                <TooltipContent side="bottom">
                  <p>You&apos;re running the latest release</p>
                </TooltipContent>
              </Tooltip>
            )}
          </div>

          <SidebarTrigger className={cn("hover:bg-accent", isCollapsed && "mx-auto")}>
            {isCollapsed ? (
              <ChevronRight className="h-4 w-4" />
            ) : (
              <ChevronLeft className="h-4 w-4" />
            )}
          </SidebarTrigger>
        </div>

        {(provider === "stack" || access?.manages_membership) && (
          <div className="mt-3 notranslate" translate="no">
            {/* Stack owns teams on hosted; Dograh owns workspaces with local auth. */}
            {provider === "stack" ? <SidebarTeamSwitcher /> : <WorkspaceSwitcher />}
          </div>
        )}
      </SidebarHeader>

      <SidebarContent className={cn("notranslate", isCollapsed && "px-0")} translate="no">
        {navSections.map((section, index) => (
          <SidebarGroup
            key={section.label ?? "overview"}
            className={index === 0 ? "mt-2" : "mt-6"}
          >
            {section.label && (
              <SidebarGroupLabel
                className={cn(
                  "notranslate text-xs font-semibold uppercase tracking-wider text-muted-foreground",
                  isCollapsed && "hidden"
                )}
                translate="no"
              >
                {section.label}
              </SidebarGroupLabel>
            )}
            <SidebarMenu>
              {section.items.map((item) => (
                <SidebarMenuItem key={item.title}>
                  {renderSidebarLink(item)}
                </SidebarMenuItem>
              ))}
            </SidebarMenu>
          </SidebarGroup>
        ))}
      </SidebarContent>

      <SidebarFooter
        className={cn("p-3 notranslate", isCollapsed && "p-2")}
        translate="no"
      >
        {isBehind && latestRelease && (
          <Tooltip>
            <TooltipTrigger asChild>
              <a
                href="https://docs.dograh.com/deployment/update"
                aria-label={`Update Dograh to v${latestRelease}`}
                target="_blank"
                rel="noopener noreferrer"
                className={cn("flex items-center gap-2 rounded-md px-2 py-2 text-xs font-medium text-amber-800 hover:bg-amber-100/70 dark:text-amber-300 dark:hover:bg-amber-950", isCollapsed && "justify-center")}
              >
                <ArrowUpCircle className="size-4 shrink-0" />
                {!isCollapsed && <span>Update to v{latestRelease}</span>}
              </a>
            </TooltipTrigger>
            <TooltipContent side={isCollapsed ? "right" : "top"}>
              <p>Update Dograh to v{latestRelease}</p>
              <p>UI v{versionInfo?.ui} · API v{versionInfo?.api}</p>
            </TooltipContent>
          </Tooltip>
        )}
        <div className="space-y-2">
          <div
            className={cn(
              "flex items-center justify-between gap-1 rounded-full border border-border/60 bg-muted/30 p-1",
              isCollapsed && "flex-col"
            )}
          >
            {/* The mobile sidebar already owns the modal focus and pointer lock. */}
            <DropdownMenu modal={!isMobile}>
              <DropdownMenuTrigger asChild>
                {userChipTrigger}
              </DropdownMenuTrigger>
              <DropdownMenuContent side="top" align="start" className="w-56" inline={isMobile}>
                <DropdownMenuLabel className="font-normal">
                  <div className="flex flex-col space-y-1">
                    {name && (
                      <p className="text-sm font-medium">{name}</p>
                    )}
                    {email && (
                      <p className="text-xs text-muted-foreground">{email}</p>
                    )}
                  </div>
                </DropdownMenuLabel>
                <DropdownMenuSeparator />
                <DropdownMenuItem asChild className="cursor-pointer">
                  <Link href="/account-settings" onClick={handleMobileNavClick}>
                    <UserRound className="mr-2 h-4 w-4" />
                    Account Settings
                  </Link>
                </DropdownMenuItem>
                <DropdownMenuItem asChild className="cursor-pointer">
                  <Link href="/settings" onClick={handleMobileNavClick}>
                    <Settings className="mr-2 h-4 w-4" />
                    Platform Settings
                  </Link>
                </DropdownMenuItem>
                <DropdownMenuItem onClick={() => logout()} className="cursor-pointer">
                  <LogOut className="mr-2 h-4 w-4" />
                  Sign out
                </DropdownMenuItem>
              </DropdownMenuContent>
            </DropdownMenu>
            {hireExpertButton}
          </div>

          <div className="mt-1 flex justify-center">
            <Tooltip>
              <TooltipTrigger asChild>
                <div className="notranslate" translate="no">
                  <ThemeToggle
                    showLabel={false}
                    className="rounded-full hover:bg-accent hover:text-accent-foreground"
                  />
                </div>
              </TooltipTrigger>
              <TooltipContent side={isCollapsed ? "right" : "top"}>
                <p>Toggle theme</p>
              </TooltipContent>
            </Tooltip>
          </div>
        </div>
      </SidebarFooter>
      <SidebarRail />
    </Sidebar>
  );
}
