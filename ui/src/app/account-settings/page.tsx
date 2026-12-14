import { redirect } from "next/navigation";

// Keep existing bookmarks and links to workspace management working.
export default function LegacyAccountSettingsPage() {
  redirect("/workspace");
}
