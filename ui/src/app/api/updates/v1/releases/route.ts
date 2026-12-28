import { publicSnapshot, unavailable } from "../responses";
import { registryReleases } from "./registry";

export async function GET() {
    if (!process.env.DOGRAH_UPDATES_ORIGIN) return unavailable(404);
    try {
        return publicSnapshot(await registryReleases(process.env.DOGRAH_ENTERPRISE_RELEASE));
    } catch {
        return unavailable();
    }
}
