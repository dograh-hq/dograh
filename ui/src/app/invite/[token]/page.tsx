import { BrandLogo } from "@/components/BrandLogo";
import { AcceptInvitation } from "@/ee";
import { uiText } from "@/lib/uiText";

export const metadata = { title: uiText("Workspace invitation · Dograh") };

export default async function InvitePage({ params }: { params: Promise<{ token: string }> }) {
    const { token } = await params;
    return (
        <main className="auth-imprint flex min-h-svh flex-col items-center bg-background px-4 py-8">
            <div className="my-auto w-full max-w-[30rem]">
                <BrandLogo className="mx-auto mb-7 h-7" />
                <div className="card-weave space-y-6 rounded-2xl border border-border/60 bg-card p-5 text-card-foreground shadow-lg [overflow-wrap:anywhere] sm:p-8">
                    <AcceptInvitation key={token} token={token} />
                </div>
            </div>
        </main>
    );
}
