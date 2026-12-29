"use client";

import { useEffect, useRef, useState } from "react";
import { toast } from "sonner";

import {
  deleteLangfuseCredentialsApiV1OrganizationsLangfuseCredentialsDelete,
  getLangfuseCredentialsApiV1OrganizationsLangfuseCredentialsGet,
  saveLangfuseCredentialsApiV1OrganizationsLangfuseCredentialsPost,
} from "@/client/sdk.gen";
import type { LangfuseCredentialsResponse } from "@/client/types.gen";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { detailFromError } from "@/lib/apiError";
import { useAuth } from "@/lib/auth";
import { uiText } from "@/lib/uiText";

export function TelemetrySection() {
  const { user, loading: authLoading } = useAuth();
  const [credentials, setCredentials] = useState<LangfuseCredentialsResponse>({
    host: "",
    public_key: "",
    secret_key: "",
    project_id: "",
    configured: false,
  });
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);
  const hasFetched = useRef(false);

  useEffect(() => {
    if (authLoading || !user || hasFetched.current) {
      return;
    }
    hasFetched.current = true;
    fetchCredentials();
  }, [authLoading, user]);

  async function fetchCredentials() {
    try {
      const { data, error } = await getLangfuseCredentialsApiV1OrganizationsLangfuseCredentialsGet();
      if (error) {
        toast.error(detailFromError(error, uiText("Failed to load telemetry credentials")));
        return;
      }
      if (data) {
        setCredentials(data);
      }
    } catch {
      toast.error(uiText("Failed to load telemetry credentials"));
    } finally {
      setLoading(false);
    }
  }

  async function handleSave(e: React.FormEvent) {
    e.preventDefault();
    setSaving(true);
    try {
      const { error } = await saveLangfuseCredentialsApiV1OrganizationsLangfuseCredentialsPost({
        body: {
          host: credentials.host ?? "",
          public_key: credentials.public_key ?? "",
          secret_key: credentials.secret_key ?? "",
          project_id: credentials.project_id ?? "",
        },
      });
      if (error) {
        toast.error(detailFromError(error, uiText("Failed to save telemetry credentials")));
        return;
      }
      toast.success(uiText("Telemetry credentials saved"));
      await fetchCredentials();
    } catch {
      toast.error(uiText("Failed to save telemetry credentials"));
    } finally {
      setSaving(false);
    }
  }

  async function handleDelete() {
    setSaving(true);
    try {
      const { error } = await deleteLangfuseCredentialsApiV1OrganizationsLangfuseCredentialsDelete();
      if (error) {
        toast.error(detailFromError(error, uiText("Failed to remove telemetry credentials")));
        return;
      }
      setCredentials({
        host: "",
        public_key: "",
        secret_key: "",
        project_id: "",
        configured: false,
      });
      toast.success(uiText("Telemetry credentials removed"));
    } catch {
      toast.error(uiText("Failed to remove telemetry credentials"));
    } finally {
      setSaving(false);
    }
  }

  if (loading) {
    return <p className="text-sm text-muted-foreground">{uiText("Loading...")}</p>;
  }

  return (
    <form onSubmit={handleSave} className="space-y-4">
      <p className="text-sm text-muted-foreground">
        {uiText("Connect your organization's Langfuse project to view traces for new runs. Opening a trace requires access to that project.")}
      </p>
      <div className="space-y-2">
        <Label htmlFor="langfuse-host">{uiText("Host")}</Label>
        <Input
          id="langfuse-host"
          placeholder="https://cloud.langfuse.com"
          value={credentials.host}
          onChange={(e) => setCredentials({ ...credentials, host: e.target.value })}
          required
        />
      </div>
      <div className="space-y-2">
        <Label htmlFor="langfuse-public-key">{uiText("Public Key")}</Label>
        <Input
          id="langfuse-public-key"
          placeholder="pk-lf-..."
          value={credentials.public_key}
          onChange={(e) => setCredentials({ ...credentials, public_key: e.target.value })}
          required
        />
      </div>
      <div className="space-y-2">
        <Label htmlFor="langfuse-secret-key">{uiText("Secret Key")}</Label>
        <Input
          id="langfuse-secret-key"
          type="password"
          placeholder="sk-lf-..."
          value={credentials.secret_key}
          onChange={(e) => setCredentials({ ...credentials, secret_key: e.target.value })}
          required
        />
      </div>
      <div className="space-y-2">
        <Label htmlFor="langfuse-project-id">{uiText("Project ID")}</Label>
        <Input
          id="langfuse-project-id"
          placeholder="cm..."
          value={credentials.project_id}
          onChange={(e) => setCredentials({ ...credentials, project_id: e.target.value })}
          required
        />
        <p className="text-xs text-muted-foreground">
          {uiText("Found in your Langfuse URL: /project/<project-id>/traces. Required to build links to your traces.")}
        </p>
      </div>
      <div className="flex gap-2">
        <Button type="submit" disabled={saving}>
          {saving ? uiText("Saving...") : uiText("Save")}
        </Button>
        {credentials.configured && (
          <Button type="button" variant="destructive" disabled={saving} onClick={handleDelete}>
            {uiText("Remove")}
          </Button>
        )}
      </div>
    </form>
  );
}
