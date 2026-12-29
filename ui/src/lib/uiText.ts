import vietnamese from "./vi.json";

export const uiLanguage = process.env.NEXT_PUBLIC_UI_LANGUAGE === "en" ? "en" : "vi";
export const uiLocale = uiLanguage === "vi" ? "vi-VN" : "en-US";

// Only translate application copy. Never pass user content or API identifiers here.
export function uiText(source: string): string {
    if (uiLanguage === "en" || !Object.hasOwn(vietnamese, source)) return source;
    return vietnamese[source as keyof typeof vietnamese];
}
