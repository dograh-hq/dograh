import type { ReactNode } from "react";

import { LiveCallsLayout } from "@/ee";

export default function Layout({ children }: { children: ReactNode }) {
    return <LiveCallsLayout>{children}</LiveCallsLayout>;
}
