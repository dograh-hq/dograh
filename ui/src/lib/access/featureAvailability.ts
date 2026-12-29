import { Feature } from "./permissions";

export const DOGRAH_CLOUD_URL = "https://app.dograh.com";

/**
 * The one place that says where a feature missing from Community can be used.
 * Lives outside `ee/` so every edition of the UI shares the same wording.
 */
export const PAID_PLANS_LABEL = "Cloud / Enterprise";
const PAID_PLANS = "Dograh Cloud or the Enterprise plan";
export const AVAILABLE_ON_PAID_PLANS = `Available on ${PAID_PLANS}`;

const SUBJECTS = {
    [Feature.LIVE_CALLS]: "Live call monitoring",
    [Feature.MULTI_WORKSPACE]: "Creating additional workspaces",
    [Feature.MEMBER_INVITES]: "Inviting members",
    [Feature.ROLE_ASSIGNMENT]: "Changing a member's role",
};

export function featureAvailability(feature: keyof typeof SUBJECTS): string {
    return `${SUBJECTS[feature]} is available on ${PAID_PLANS}.`;
}
