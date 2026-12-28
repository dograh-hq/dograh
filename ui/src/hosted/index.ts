// Self-hosted builds always land in the user's workspace.
export const hostedLandingPage: (headers: { Authorization: string }) => Promise<string | null> =
    async () => null;
