import { uiText } from "@/lib/uiText";
import { FilterAttribute } from "@/types/filters";

// Shared filter attribute definitions
export const baseFilterAttributes: Record<string, Omit<FilterAttribute, "id">> = {
  dateRange: {
    type: "dateRange",
    label: uiText("Date and Time Range"),
    config: {
      maxRangeDays: 30,
      datePresets: ["today", "yesterday", "last7days", "last30days"],
    },
  },
  dispositionCode: {
    type: "multiSelect",
    label: uiText("Disposition Code"),
    config: {
      // Populated at runtime from the backend catalog — see
      // useDispositionCodes. Left empty here so no screen can ship a stale
      // copy of the list.
      options: [],
      searchable: true,
      showSelectAll: true,
    },
  },
  duration: {
    type: "numberRange",
    label: uiText("Call Duration"),
    config: {
      min: 0,
      max: 86400,
      step: 1,
      unit: "seconds",
      numberPresets: [
        { label: uiText("< 1 min"), min: 0, max: 60 },
        { label: uiText("1-5 min"), min: 60, max: 300 },
        { label: uiText("> 5 min"), min: 300, max: 86400 },
      ],
    },
  },
  status: {
    type: "radio",
    label: uiText("Completion Status"),
    config: {
      radioOptions: [
        { label: uiText("Completed"), value: "completed" },
        { label: uiText("In Progress"), value: "in_progress" },
        { label: uiText("All"), value: "all" },
      ],
      defaultValue: "all",
    },
  },
  callTags: {
    type: "tags",
    label: uiText("Tags"),
    config: {
      placeholder: uiText("Enter tags"),
    },
  },
  tokenUsage: {
    type: "numberRange",
    label: uiText("Token Usage"),
    config: {
      min: 0,
      max: 10000,
      step: 0.01,
      unit: "tokens",
    },
  },
  runId: {
    type: "number",
    label: uiText("Workflow Run ID"),
    config: {
      placeholder: uiText("Enter run ID"),
      min: 1,
      max: 9999999,
      step: 1,
    },
  },
  workflowId: {
    type: "number",
    label: uiText("Workflow ID"),
    config: {
      placeholder: uiText("Enter workflow ID"),
      min: 1,
      max: 999999,
      step: 1,
    },
  },
  callerNumber: {
    type: "text",
    label: uiText("Caller Number"),
    config: {
      placeholder: uiText("Enter caller number (partial match)"),
      maxLength: 20,
    },
  },
  calledNumber: {
    type: "text",
    label: uiText("Called Number"),
    config: {
      placeholder: uiText("Enter called number (partial match)"),
      maxLength: 20,
    },
  },
  callDirection: {
    type: "radio",
    label: uiText("Direction"),
    config: {
      radioOptions: [
        { label: uiText("Inbound"), value: "inbound" },
        { label: uiText("Outbound"), value: "outbound" },
        { label: uiText("All"), value: "all" },
      ],
      defaultValue: "all",
    },
  },
  callChannel: {
    type: "radio",
    label: uiText("Type"),
    config: {
      radioOptions: [
        { label: uiText("Telephony"), value: "telephony" },
        { label: uiText("Web call"), value: "web" },
        { label: uiText("Text chat"), value: "chat" },
        { label: uiText("All"), value: "all" },
      ],
      defaultValue: "all",
    },
  },
  campaignId: {
    type: "number",
    label: uiText("Campaign ID"),
    config: {
      placeholder: uiText("Enter campaign ID"),
      min: 1,
      max: 9999999,
      step: 1,
    },
  },
};

// Helper function to create filter attributes with proper IDs
export function createFilterAttributes(
  attributeKeys: string[],
  overrides?: Record<string, Partial<Omit<FilterAttribute, "id">>>
): FilterAttribute[] {
  return attributeKeys.map((key) => {
    const baseAttr = baseFilterAttributes[key];
    if (!baseAttr) {
      throw new Error(`Unknown filter attribute key: ${key}`);
    }

    const override = overrides?.[key] || {};

    return {
      id: key,
      ...baseAttr,
      ...override,
      config: {
        ...baseAttr.config,
        ...(override.config || {}),
      },
    };
  });
}

export function withDispositionCodeOptions(
  attributes: FilterAttribute[],
  options: string[]
): FilterAttribute[] {
  return attributes.map(attribute => (
    attribute.id === "dispositionCode"
      ? {
          ...attribute,
          config: {
            ...attribute.config,
            options,
          },
        }
      : attribute
  ));
}

// Default workflow filter attributes
export const workflowFilterAttributes = createFilterAttributes([
  "dateRange",
  "dispositionCode",
  "duration",
  "status",
  "tokenUsage",
]);

// Usage page filter attributes (simplified for regular users)
export const usageFilterAttributes = createFilterAttributes(
  [
    "dateRange",
    "duration",
    "dispositionCode",
    "callDirection",
    "callChannel",
    "callerNumber",
    "calledNumber",
    "runId",
    "workflowId",
    "campaignId",
  ],
  {
    runId: {
      label: uiText("Run ID"),
    },
    workflowId: {
      label: uiText("Agent ID"),
    },
    dateRange: {
      label: uiText("Date Range"),
      config: {
        maxRangeDays: 90,
        datePresets: ["today", "yesterday", "last7days", "last30days"],
      },
    },
    dispositionCode: {
      label: uiText("Disposition"),
      config: {
        searchable: true,
        showSelectAll: true,
      },
    },
    duration: {
      label: uiText("Duration"),
      config: {
        min: 0,
        max: 3600, // Up to 1 hour
        step: 1,
        unit: "seconds",
        numberPresets: [
          { label: uiText("< 30 sec"), min: 0, max: 30 },
          { label: uiText("30 sec - 1 min"), min: 30, max: 60 },
          { label: uiText("1-3 min"), min: 60, max: 180 },
          { label: uiText("3-5 min"), min: 180, max: 300 },
          { label: uiText("> 5 min"), min: 300, max: 3600 },
        ],
      },
    },
  }
);
