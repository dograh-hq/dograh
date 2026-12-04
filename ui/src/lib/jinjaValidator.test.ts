import { describe, expect, it } from "vitest";

import { validateJinjaSyntax } from "./jinjaValidator";

describe("validateJinjaSyntax", () => {
    it("returns valid for simple plain text", () => {
        const result = validateJinjaSyntax("Hello world, this is a prompt.");
        expect(result.isValid).toBe(true);
        expect(result.error).toBeNull();
    });

    it("returns valid for closed variables", () => {
        const result = validateJinjaSyntax("Hello {{ name }}, balance is {{ balance }}.");
        expect(result.isValid).toBe(true);
        expect(result.error).toBeNull();
    });

    it("returns invalid for unclosed variable brackets", () => {
        const result = validateJinjaSyntax("Hello {{ name, how are you?");
        expect(result.isValid).toBe(false);
        expect(result.error).toContain("Unclosed variable delimiter");
    });

    it("returns valid for balanced if/else/endif", () => {
        const template = `
            {% if is_vip %}
                Offer 20% discount.
            {% elif is_loyal %}
                Offer 10% discount.
            {% else %}
                Standard rate.
            {% endif %}
        `;
        const result = validateJinjaSyntax(template);
        expect(result.isValid).toBe(true);
        expect(result.error).toBeNull();
    });

    it("returns invalid for unclosed if block", () => {
        const template = `
            {% if is_vip %}
                Offer 20% discount.
        `;
        const result = validateJinjaSyntax(template);
        expect(result.isValid).toBe(false);
        expect(result.error).toContain("Unclosed '{% if %}' block");
    });

    it("returns invalid for unexpected endif", () => {
        const template = "Hello world {% endif %}";
        const result = validateJinjaSyntax(template);
        expect(result.isValid).toBe(false);
        expect(result.error).toContain("Found '{% endif %}' without a matching '{% if %}'");
    });

    it.each(["{% for item in items %}{{ item }}{% endfor %}", "{% set a = 1 %}"])(
        "rejects unsupported statements in %s",
        (template) => expect(validateJinjaSyntax(template).isValid).toBe(false),
    );

    // Illogical / Malformed condition tests
    it("returns invalid for empty condition in if block", () => {
        const template = "{% if %}hello{% endif %}";
        const result = validateJinjaSyntax(template);
        expect(result.isValid).toBe(false);
        expect(result.error).toContain("Missing condition expression");
    });

    it("returns invalid for single = assignment in condition", () => {
        const template = '{% if status = "active" %}hello{% endif %}';
        const result = validateJinjaSyntax(template);
        expect(result.isValid).toBe(false);
        expect(result.error).toContain("Use '==' for comparison instead of single '='");
    });

    it("returns invalid for JS-style && and || in conditions", () => {
        const resAnd = validateJinjaSyntax("{% if a && b %}hello{% endif %}");
        expect(resAnd.isValid).toBe(false);
        expect(resAnd.error).toContain("Use 'and' instead of '&&'");

        const resOr = validateJinjaSyntax("{% if a || b %}hello{% endif %}");
        expect(resOr.isValid).toBe(false);
        expect(resOr.error).toContain("Use 'or' instead of '||'");
    });

    it("returns invalid for dangling comparison operators", () => {
        const resEnd = validateJinjaSyntax("{% if amount > %}hello{% endif %}");
        expect(resEnd.isValid).toBe(false);
        expect(resEnd.error).toContain("missing value after operator");

        const resStart = validateJinjaSyntax("{% if > 500 %}hello{% endif %}");
        expect(resStart.isValid).toBe(false);
        expect(resStart.error).toContain("missing variable before operator");
    });

    it("returns invalid for unterminated string quotes in condition", () => {
        const template = '{% if name == "john %}hello{% endif %}';
        const result = validateJinjaSyntax(template);
        expect(result.isValid).toBe(false);
        expect(result.error).toContain("Unterminated string quote");
    });

    it("returns invalid for system or private attributes", () => {
        const template = "{{ user._secret_key }}";
        const result = validateJinjaSyntax(template);
        expect(result.isValid).toBe(false);
        expect(result.error).toContain("Accessing system attribute '_secret_key' is not permitted");
    });

    it("returns invalid for forbidden reflection functions", () => {
        const template = "{{ eval('1+1') }}";
        const result = validateJinjaSyntax(template);
        expect(result.isValid).toBe(false);
        expect(result.error).toContain("Function 'eval' is not permitted");
    });

    it("returns invalid for exponentiation ** operator", () => {
        const template = "{{ 2 ** 10 }}";
        const result = validateJinjaSyntax(template);
        expect(result.isValid).toBe(false);
        expect(result.error).toContain("Exponentiation ('**') is not permitted");
    });

    it("returns invalid for disallowed template tags (include, import, macro)", () => {
        const resInc = validateJinjaSyntax('{% include "secret.txt" %}');
        expect(resInc.isValid).toBe(false);
        expect(resInc.error).toContain("Tag '{% include %}' is not permitted");

        const resMacro = validateJinjaSyntax("{% macro test() %}{% endmacro %}");
        expect(resMacro.isValid).toBe(false);
        expect(resMacro.error).toContain("Tag '{% macro %}' is not permitted");
    });

    it("returns invalid for indirect private attribute access via attr filter or subscript", () => {
        const resAttr = validateJinjaSyntax('{{ user | attr("_secret") }}');
        expect(resAttr.isValid).toBe(false);
        expect(resAttr.error).toContain("Accessing system attribute '_secret' is not permitted");

        const resSub = validateJinjaSyntax('{{ user["_token"] }}');
        expect(resSub.isValid).toBe(false);
        expect(resSub.error).toContain("Accessing system attribute '_token' is not permitted");
    });

    it("returns invalid for large string multiplication factors", () => {
        const template = '{{ "A" * 1000 }}';
        const result = validateJinjaSyntax(template);
        expect(result.isValid).toBe(false);
        expect(result.error).toContain("String multiplication factor exceeds maximum allowable limit of 500");
    });

    it("allows markdown bold outside Jinja tags without triggering exponentiation block", () => {
        const template = "**Note:** Please ask customer {{ name }} for details.";
        const result = validateJinjaSyntax(template);
        expect(result.isValid).toBe(true);
        expect(result.error).toBeNull();
    });

    it("allows apostrophe in double-quoted strings without flagging unterminated quotes", () => {
        const template = '{% if name == "O\'Brien" %}Hello{% endif %}';
        const result = validateJinjaSyntax(template);
        expect(result.isValid).toBe(true);
        expect(result.error).toBeNull();
    });

    it("recognizes whitespace-trimming delimiters {%- and -%}", () => {
        const template = "{%- if active -%}yes{%- endif -%}";
        const result = validateJinjaSyntax(template);
        expect(result.isValid).toBe(true);
        expect(result.error).toBeNull();
    });


});

it("keeps Unicode legacy names and punctuation fallbacks in legacy mode", async () => {
    const { usesJinja } = await import("./jinjaValidator");
    expect(usesJinja("{{ café }} {{ name | there! }}")).toBe(false);
    expect(usesJinja("{{ name | upper() }}")).toBe(true);
});

it("ignores commented tags and checks the next live tag", () => {
    expect(validateJinjaSyntax("{# {% set x = 1 %} {{ #}Hello").isValid).toBe(true);
    expect(validateJinjaSyntax("{# example #}{%+ for x in xs +%}").isValid).toBe(false);
    expect(validateJinjaSyntax("{%+ if vip +%}Hello{%+ endif +%}").isValid).toBe(true);
});

it("stops at an unfinished comment and skips complete comment bodies", () => {
    const unfinished = "{% if vip %}{% endif %}" + "{#".repeat(30_000);
    expect(validateJinjaSyntax(unfinished).error).toContain("Unclosed Jinja comment");
    expect(validateJinjaSyntax(unfinished + "#}").isValid).toBe(true);
    expect(validateJinjaSyntax('{{ "{#" }}{% if vip %}Hi{% endif %}').isValid).toBe(true);
});

it("keeps mixed quote styles in separate condition literals", () => {
    const template = `{% if mark == '"' and name == "Ada" %}yes{% endif %}`;
    expect(validateJinjaSyntax(template)).toEqual({ isValid: true, error: null });
});
