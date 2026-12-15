'use client';

import type { FolderListItem } from '@/client/types.gen';

import { WorkflowTable } from '../WorkflowTable';
import { FolderSection } from './FolderSection';

interface AgentFolderViewProps {
    /** Active (non-archived) agents only. */
    activeCount: number;
    folders: FolderListItem[];
}

/**
 * Renders active agents grouped into collapsible folder sections.
 *
 * When the organization has no folders yet, this falls back to the original
 * flat table so the feature stays invisible until someone creates a folder.
 */
export function AgentFolderView({ activeCount, folders }: AgentFolderViewProps) {
    // No folders → keep the original flat list (no folder chrome, nowhere to move to).
    if (folders.length === 0) {
        return <WorkflowTable count={activeCount} showArchived={false} />;
    }

    const uncategorized = activeCount - folders.reduce((sum, folder) => sum + folder.active_count, 0);

    return (
        <div className="space-y-1">
            {folders.map((folder) => (
                <FolderSection
                    key={folder.id}
                    kind="folder"
                    folder={folder}
                    count={folder.active_count}
                    allFolders={folders}
                    defaultOpen={false}
                />
            ))}
            {uncategorized > 0 && (
                <FolderSection
                    kind="uncategorized"
                    count={uncategorized}
                    allFolders={folders}
                />
            )}
        </div>
    );
}
