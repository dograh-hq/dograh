/**
 * Client-side Jinja2 template validator and tokenizer.
 * Validates balanced tags, unclosed blocks, well-formed syntax,
 * and detects illogical/malformed conditions.
 */

export interface JinjaValidationResult {
    isValid: boolean;
    error: string | null;
}

/**
 * Validates the expression inside an `if`, `elif`, or `for` block.
 * Catches common mistakes like single `=`, `&&`/`||`, dangling operators, or missing quotes.
 */
function validateBlockExpression(tag: string, expr: string): string | null {
    const trimmed = expr.trim();

    if (tag === "if" || tag === "elif") {
        if (!trimmed) {
            return `Missing condition expression in '{% ${tag} %}'`;
        }
        if (trimmed.includes("&&")) {
            return `Use 'and' instead of '&&' in Jinja condition: '{% ${tag} ${trimmed} %}'`;
        }
        if (trimmed.includes("||")) {
            return `Use 'or' instead of '||' in Jinja condition: '{% ${tag} ${trimmed} %}'`;
        }
        // Single '=' assignment check (must not be preceded/followed by '=', '>', '<', '!')
        if (/(?<![=><!])=(?![=~])/.test(trimmed)) {
            return `Use '==' for comparison instead of single '=' in '{% ${tag} ${trimmed} %}'`;
        }
        // Dangling comparison at end: >, <, >=, <=, ==, !=
        if (/(?:>|<|>=|<=|==|!=)\s*$/.test(trimmed)) {
            return `Incomplete condition in '{% ${tag} ${trimmed} %}' — missing value after operator`;
        }
        // Dangling comparison at start
        if (/^\s*(?:>|<|>=|<=|==|!=)/.test(trimmed)) {
            return `Incomplete condition in '{% ${tag} ${trimmed} %}' — missing variable before operator`;
        }
        // Unterminated quotes (strip valid double- and single-quoted strings first)
        const strippedQuotes = trimmed
            .replace(/"(?:[^"\\]|\\.)*"/g, "")
            .replace(/'(?:[^'\\]|\\.)*'/g, "");
        if (strippedQuotes.includes('"') || strippedQuotes.includes("'")) {
            return `Unterminated string quote in '{% ${tag} ${trimmed} %}'`;
        }
    }

    return null;
}

export function validateJinjaSyntax(template: string | null | undefined): JinjaValidationResult {
    if (!template || typeof template !== "string") {
        return { isValid: true, error: null };
    }

    const tags: string[] = [];
    let start = 0;
    let closer = "";
    let quote = "";
    for (let i = 0; i < template.length; i++) {
        const char = template[i];
        if (closer) {
            if (quote) {
                if (char === "\\") i++;
                else if (char === quote) quote = "";
            } else if (char === '"' || char === "'") {
                quote = char;
            } else if (template.startsWith(closer, i)) {
                tags.push(template.slice(start, i + 2));
                closer = "";
                i++;
            }
        } else if (template.startsWith("{#", i)) {
            const end = template.indexOf("#}", i + 2);
            if (end === -1) return { isValid: false, error: "Unclosed Jinja comment — missing closing '#}'" };
            i = end + 1;
        } else if (template.startsWith("{%", i) || template.startsWith("{{", i)) {
            start = i;
            closer = template[i + 1] === "%" ? "%}" : "}}";
            i++;
        }
    }
    if (closer) {
        // Report expression errors (such as an unterminated quote) on a closed block.
        if (quote && closer === "%}") {
            return { isValid: false, error: "Unterminated string quote in Jinja block" };
        }
        return { isValid: false, error: closer === "%}"
            ? "Unclosed Jinja block delimiter '{%' — missing closing '%}'"
            : "Unclosed variable delimiter '{{' — missing closing '}}'" };
    }
    if (!tags.length) return { isValid: true, error: null };
    template = tags.join("\n");

    // 2. Security & Policy: Block system attributes, reflection functions, file inclusion, and CPU hangs
    for (const seg of tags) {
        if (seg.includes("**")) {
            return {
                isValid: false,
                error: "Exponentiation ('**') is not permitted in prompt templates.",
            };
        }
    }

    const disallowedTagMatch = template.match(/\{%[-+]?\s*(include|import|from|extends|macro|call)\b/);
    if (disallowedTagMatch) {
        return {
            isValid: false,
            error: `Tag '{% ${disallowedTagMatch[1]} %}' is not permitted in prompt templates.`,
        };
    }

    const privateAttrMatch = template.match(/\.\s*(_[A-Za-z0-9_]+|format|format_map|mro|subclasses)\b/);
    if (privateAttrMatch) {
        return {
            isValid: false,
            error: `Accessing system attribute '${privateAttrMatch[1]}' is not permitted in templates.`,
        };
    }

    const indirectAttrMatch = template.match(/\|\s*attr\s*\(\s*["'](_[A-Za-z0-9_]+|format|format_map|mro|subclasses)["']\s*\)|\[\s*["'](_[A-Za-z0-9_]+)["']\s*\]/);
    if (indirectAttrMatch) {
        return {
            isValid: false,
            error: `Accessing system attribute '${indirectAttrMatch[1] || indirectAttrMatch[2]}' is not permitted in templates.`,
        };
    }

    const forbiddenFuncMatch = template.match(/\b(eval|exec|open|compile|__import__|lipsum|cycler|joiner)\s*\(/);
    if (forbiddenFuncMatch) {
        return {
            isValid: false,
            error: `Function '${forbiddenFuncMatch[1]}' is not permitted in templates.`,
        };
    }

    const mulMatches = template.matchAll(/(?:["'][^"']*["']\s*\*\s*(\d+)|\b(\d+)\s*\*\s*["'][^"']*["'])/g);
    for (const m of mulMatches) {
        const factor = parseInt(m[1] || m[2], 10);
        if (factor > 500) {
            return {
                isValid: false,
                error: `String multiplication factor exceeds maximum allowable limit of 500: '${factor}'`,
            };
        }
    }

    let depth = 0;
    for (const match of template.matchAll(/\{%[-+]?\s*(\w+)\b([\s\S]*?)[-+]?%\}/g)) {
        const [, tag, expression] = match;
        if (!["if", "elif", "else", "endif"].includes(tag)) {
            return { isValid: false, error: `Tag '{% ${tag} %}' is not permitted in prompt templates.` };
        }
        const error = validateBlockExpression(tag, expression);
        if (error) return { isValid: false, error };
        if (tag === "if") depth++;
        else if (depth === 0) {
            return { isValid: false, error: `Found '{% ${tag} %}' without a matching '{% if %}' block` };
        } else if (tag === "endif") depth--;
    }
    if (depth) {
        return { isValid: false, error: "Unclosed '{% if %}' block — please close it with '{% endif %}'" };
    }

    return { isValid: true, error: null };
}


export const JINJA_PREFIX = "{# dograh:jinja #}";

export function usesJinja(value: string): boolean {
    if (value.startsWith(JINJA_PREFIX) || value.includes("{%")) return true;
    const legacy = new RegExp(String.raw`\{\{\s*[\p{L}\p{N}_./-]+\s*(?:\|\s*(?:fallback:[^{}]*|[^{}|()]+))?\s*\}\}`, "gu");
    return value.includes("{{") && value.replace(legacy, "").includes("{{");
}

export function validatePromptSyntax(value: string): JinjaValidationResult {
    return usesJinja(value)
        ? validateJinjaSyntax(value.startsWith(JINJA_PREFIX) ? value.slice(JINJA_PREFIX.length) : value)
        : { isValid: true, error: null };
}
