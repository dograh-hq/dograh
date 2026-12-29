// Shared reassurance line shown beneath every lead-form submit. A small,
// consistent trust signal — keeps the promise identical across all forms.

import { uiText } from "@/lib/uiText";
export function FormTrustLine() {
  return (
    <p className="text-center text-xs text-muted-foreground">
      {uiText("Average response: under 10 minutes during business hours.")}
    </p>
  );
}
