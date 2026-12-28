export type ReleaseEdition = "community" | "enterprise";
export type Releases = { schema_version: 1; community: string; enterprise: string | null };

export function isVersion(tag: unknown): tag is string {
    return typeof tag === "string" && /^\d{1,6}\.\d{1,6}\.\d{1,6}$/.test(tag);
}

export function compareVersions(a: string, b: string): number {
    const left = a.split(".").map(Number);
    const right = b.split(".").map(Number);
    return left[0] - right[0] || left[1] - right[1] || left[2] - right[2];
}
