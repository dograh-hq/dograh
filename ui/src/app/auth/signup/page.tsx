"use client";

import Link from "next/link";
import { useState } from "react";

import { signupApiV1AuthSignupPost } from "@/client/sdk.gen";
import { AuthEnterpriseCTA } from "@/components/auth/AuthEnterpriseCTA";
import { AuthShell } from "@/components/auth/AuthShell";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { detailFromError } from "@/lib/apiError";
import { uiText } from "@/lib/uiText";

export default function SignupPage() {
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [confirmPassword, setConfirmPassword] = useState("");
  const [loading, setLoading] = useState(false);
  const [emailTaken, setEmailTaken] = useState(false);
  const [error, setError] = useState("");

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    setEmailTaken(false);
    setError("");

    if (password.length < 8) {
      setError(uiText("Password must be at least 8 characters"));
      return;
    }

    if (password !== confirmPassword) {
      setError(uiText("Passwords do not match"));
      return;
    }

    setLoading(true);

    try {
      const res = await signupApiV1AuthSignupPost({
        body: { email, password },
      });

      if (res.error || !res.data) {
        if (res.response?.status === 409) setEmailTaken(true);
        else setError(detailFromError(res.error, uiText("Signup failed")));
        return;
      }

      // Set httpOnly cookies via server route
      await fetch("/api/auth/session", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ token: res.data.token, user: res.data.user }),
      });

      window.location.href = "/after-sign-in";
    } catch {
      setError(uiText("An error occurred. Please try again."));
    } finally {
      setLoading(false);
    }
  };

  return (
    <AuthShell enterpriseSlot={<AuthEnterpriseCTA />}>
      <div className="space-y-1.5 text-center">
        <h1 className="text-2xl font-semibold tracking-tight">{uiText("Create an account")}</h1>
        <p className="text-sm text-muted-foreground">{uiText("Enter your details to get started")}</p>
      </div>

      <form onSubmit={handleSubmit} className="space-y-4">
        <div className="space-y-2">
          <Label htmlFor="email">Email</Label>
          <Input
            id="email"
            type="email"
            placeholder="you@example.com"
            value={email}
            onChange={(e) => {
              setEmail(e.target.value);
              setEmailTaken(false);
            }}
            readOnly={loading}
            aria-invalid={emailTaken}
            aria-describedby={emailTaken ? "email-error" : undefined}
            required
          />
          {emailTaken && (
            <p id="email-error" role="alert" className="text-sm text-destructive">
              {uiText("An account with this email already exists.")}{" "}
              <Link href="/auth/login" className="font-medium underline underline-offset-4">
                {uiText("Sign in instead")}
              </Link>
            </p>
          )}
        </div>
        <div className="space-y-2">
          <Label htmlFor="password">{uiText("Password")}</Label>
          <Input
            id="password"
            type="password"
            placeholder={uiText("At least 8 characters")}
            value={password}
            onChange={(e) => setPassword(e.target.value)}
            required
            minLength={8}
          />
        </div>
        <div className="space-y-2">
          <Label htmlFor="confirmPassword">{uiText("Confirm password")}</Label>
          <Input
            id="confirmPassword"
            type="password"
            placeholder={uiText("Confirm your password")}
            value={confirmPassword}
            onChange={(e) => setConfirmPassword(e.target.value)}
            required
            minLength={8}
          />
        </div>
        {error && <p role="alert" className="text-sm text-destructive">{error}</p>}
        <Button type="submit" className="w-full" disabled={loading}>
          {loading ? uiText("Creating account...") : uiText("Create account")}
        </Button>
      </form>

      <p className="text-center text-sm text-muted-foreground">
        {uiText("Already have an account?")}{" "}
        <Link href="/auth/login" className="text-primary underline-offset-4 hover:underline">
          {uiText("Sign in")}
        </Link>
      </p>
    </AuthShell>
  );
}
