import { Suspense } from 'react';

import { getWorkflowCountApiV1WorkflowCountGet, listFoldersApiV1FolderGet } from '@/client/sdk.gen';
import type { FolderListItem } from '@/client/types.gen';
import { PageShell } from '@/components/layout/PageShell';
import { Card, CardContent } from '@/components/ui/card';
import { CreateWorkflowButton } from "@/components/workflow/CreateWorkflowButton";
import { AgentFolderView } from '@/components/workflow/folders/AgentFolderView';
import { CreateFolderButton } from '@/components/workflow/folders/CreateFolderButton';
import { FolderSection } from '@/components/workflow/folders/FolderSection';
import { UploadWorkflowButton } from '@/components/workflow/UploadWorkflowButton';
import { getServerAccessToken, getServerAuthProvider } from '@/lib/auth/server';
import logger from '@/lib/logger';
import { uiText } from "@/lib/uiText";


export const dynamic = 'force-dynamic';

// Server component for workflow list
async function WorkflowList() {
    const authProvider = await getServerAuthProvider();
    const accessToken = await getServerAccessToken();

    if (!accessToken) {
        // If no token, user needs to sign in
        const { redirect } = await import('next/navigation');
        if (authProvider === 'stack') {
            redirect('/');
        } else {
            // For OSS mode, this shouldn't happen as token is auto-generated
            return (
                <div className="text-red-500">
                    {uiText("Authentication required. Please refresh the page.")}
                </div>
            );
        }
    }

    try {
        const headers = { Authorization: `Bearer ${accessToken}` };
        const [counts, folderResponse] = await Promise.all([
            getWorkflowCountApiV1WorkflowCountGet({ headers }),
            listFoldersApiV1FolderGet({ headers }).catch((error) => ({ error, data: undefined })),
        ]);
        if (counts.error || !counts.data) throw new Error(uiText("Failed to load agent counts"));
        // If folders are unavailable, show all active agents in a single table.
        if (folderResponse.error) logger.error('Failed to load agent folders');
        const folders: FolderListItem[] = folderResponse.data ?? [];
        const { active, archived } = counts.data;

        return (
            <>
                {/* Active Workflows Section */}
                <div className="mb-8">
                    <h2 className="text-xl font-semibold mb-4">{uiText("Active Agents")}</h2>
                    {active > 0 || folders.length > 0 ? (
                        <AgentFolderView activeCount={active} uncategorized={counts.data.uncategorized} folders={folders} />
                    ) : (
                        <Card>
                            <CardContent className="p-8 text-center text-muted-foreground">
                                {uiText("No active workflows found. Create your first workflow to get started.")}
                            </CardContent>
                        </Card>
                    )}
                </div>

                {/* Archived Section — collapsible, same design as the folder/Uncategorized sections */}
                {archived > 0 && (
                    <div className="mb-8">
                        <FolderSection kind="archived" count={archived} />
                    </div>
                )}
            </>
        );
    } catch (err) {
        logger.error(`Error fetching workflows: ${err}`);
        return (
            <div className="text-red-500">
                {uiText("Failed to load Workflows. Please Try Again Later.")}
            </div>
        );
    }
}

async function PageContent() {

    const workflowList = await WorkflowList();

    return (
        <PageShell>
            {/* Your Workflows Section */}
            <div className="mb-6">
                <div className="flex justify-between items-center mb-6">
                    <h1 className="text-2xl font-bold">{uiText("Your Agents")}</h1>
                    <div className="flex gap-2">
                        <UploadWorkflowButton />
                        <CreateFolderButton />
                        <CreateWorkflowButton />
                    </div>
                </div>
                {workflowList}
            </div>
        </PageShell>
    );
}

function WorkflowsLoading() {
    return (
        <PageShell>
            {/* Get Started Section Loading */}
            <div className="mb-12">
                <div className="h-8 w-48 bg-muted rounded mb-6"></div>
                <div className="grid grid-cols-1 md:grid-cols-2 lg:grid-cols-3 gap-6">
                    {Array.from({ length: 3 }, (_, i) => (
                        <Card key={i}>
                            <CardContent className="p-0">
                                <div className="h-40 bg-muted/70" />
                            </CardContent>
                        </Card>
                    ))}
                </div>
            </div>

            {/* Your Workflows Section Loading */}
            <div className="mb-6">
                <div className="flex justify-between items-center mb-6">
                    <div className="h-8 w-48 bg-muted rounded"></div>
                    <div className="h-10 w-32 bg-muted rounded"></div>
                </div>
                <Card>
                    <CardContent className="p-0">
                        <div className="h-96 bg-muted/70" />
                    </CardContent>
                </Card>
            </div>
        </PageShell>
    );
}

export default function WorkflowPage() {
    return (
        <Suspense fallback={<WorkflowsLoading />}>
            <PageContent />
        </Suspense>
    );
}
