"use client";

import { Trash2 } from "lucide-react";
import { useState } from "react";

import { deleteWorkspaceApiV1OrganizationsCurrentDelete } from "@/client/sdk.gen";
import type { WorkspaceSummary } from "@/client/types.gen";
import { PageSection } from "@/components/layout/PageLayout";
import {
    AlertDialog,
    AlertDialogCancel,
    AlertDialogContent,
    AlertDialogDescription,
    AlertDialogFooter,
    AlertDialogHeader,
    AlertDialogTitle,
    AlertDialogTrigger,
} from "@/components/ui/alert-dialog";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { detailFromError } from "@/lib/apiError";
import { restartApp } from "@/lib/browserReload";
import { uiText } from "@/lib/uiText";

export function DeleteWorkspaceSection({ workspace }: { workspace: WorkspaceSummary }) {
    const [open, setOpen] = useState(false);
    const [confirmation, setConfirmation] = useState("");
    const [deleting, setDeleting] = useState(false);
    const [error, setError] = useState<string | null>(null);
    const matches = confirmation === workspace.name;

    const handleDelete = async () => {
        if (!matches || deleting) return;
        setDeleting(true);
        setError(null);
        const result = await deleteWorkspaceApiV1OrganizationsCurrentDelete({
            body: { organization_id: workspace.id, confirmation_name: confirmation },
        }).catch(() => null);
        if (!result || result.error) {
            setDeleting(false);
            setError(detailFromError(result?.error, uiText("Could not delete the workspace.")));
            return;
        }
        restartApp();
    };

    return (
        <PageSection
            title={uiText("Delete workspace")}
            description={uiText("Everyone will lose access to this workspace. Dograh will keep its workflows, call history and files.")}
        >
            <AlertDialog open={open} onOpenChange={(next) => {
                if (deleting) return;
                setOpen(next);
                setConfirmation("");
                setError(null);
            }}>
                <AlertDialogTrigger asChild>
                    <Button variant="destructive"><Trash2 aria-hidden />{uiText("Delete workspace")}</Button>
                </AlertDialogTrigger>
                <AlertDialogContent>
                    <AlertDialogHeader>
                        <AlertDialogTitle className="break-words">{uiText("Delete")} {workspace.name}?</AlertDialogTitle>
                        <AlertDialogDescription>
                            {uiText("Everyone will lose access immediately. You can’t undo this in the app.")}
                            {workspace.stack_team_id && " The Stack Auth team will remain intact."}
                        </AlertDialogDescription>
                    </AlertDialogHeader>
                    <div className="space-y-2">
                        <Label htmlFor="confirm-workspace" className="block break-words">
                            {uiText("Type")} <strong>{workspace.name}</strong> {uiText("to confirm")}
                        </Label>
                        <Input
                            id="confirm-workspace"
                            autoComplete="off"
                            value={confirmation}
                            onChange={(event) => setConfirmation(event.target.value)}
                            disabled={deleting}
                        />
                        {error && <p role="alert" className="text-sm text-destructive">{error}</p>}
                    </div>
                    <AlertDialogFooter>
                        <AlertDialogCancel disabled={deleting}>{uiText("Cancel")}</AlertDialogCancel>
                        <Button variant="destructive" disabled={!matches || deleting} onClick={handleDelete}>
                            {deleting ? uiText("Deleting…") : uiText("Confirm deletion")}
                        </Button>
                    </AlertDialogFooter>
                </AlertDialogContent>
            </AlertDialog>
        </PageSection>
    );
}
