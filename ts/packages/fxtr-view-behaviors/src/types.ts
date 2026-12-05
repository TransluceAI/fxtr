import type { DataMap, EntityData } from "fxtr-view";

export const CHAT_ROLLOUT = "org.transluce.behaviors.ChatRollout.v2";
export const CONTEXT_TURN = "org.transluce.behaviors.ContextTurn.v2";
export const MODEL_TURN = "org.transluce.behaviors.ModelTurn.v2";
export const END_ROLLOUT = "org.transluce.behaviors.EndRollout.v2";
export const TRANSCRIPT = "org.transluce.behaviors.Transcript.v1";
export const TRANSCRIPT_GROUP = "org.transluce.behaviors.TranscriptGroup.v1";
export const AGENT_RUN = "org.transluce.behaviors.AgentRun.v1";
export const SET_SYSTEM_MESSAGE = "org.transluce.behaviors.SetSystemMessage.v1";
export const MODEL_RESPONSE = "org.transluce.behaviors.ModelResponse.v2";

/** Wire shapes of behaviors/types. Tagged inline records are maps, not entity references. */

/** Rollout and turn metadata: one tagged record per entry, its type chosen by the producer
 *  (e.g. a `ModelResponse` that a model recorded on its turn). */
export type MetadataEntries = readonly EntityData[];
export interface TextContent extends EntityData {
  readonly type: "text";
  readonly text: string;
}
/** A reasoning block. `reasoning` is the model's own reasoning and `summary` is the provider's
 *  summary of it. A block has one, both, or neither. `redacted` says the provider withheld the
 *  reasoning. A block with neither text is not redacted unless `redacted` is true.
 *  `reasoning_state` is a provider payload that only the provider's codec reads, so a viewer never
 *  shows it. */
export interface ReasoningContent extends EntityData {
  readonly type: "reasoning";
  readonly reasoning: string | null;
  readonly summary: string | null;
  readonly redacted: boolean;
  readonly reasoning_state: EntityData | null;
}

/** A reasoning block as version 2 of the type stores it: one `text`, and a `form` that says
 *  whether the text is the model's own reasoning (`full`) or a summary, or that the provider
 *  withheld it (`redacted`, with empty text). Only `readReasoning` reads this shape. */
export interface ReasoningContentV2 extends EntityData {
  readonly type: "reasoning";
  readonly text: string;
  readonly form: "full" | "summary" | "redacted";
  readonly reasoning_state: EntityData | null;
}

/** What a reasoning block holds, whichever version of the type stored it: the model's own
 *  reasoning, the provider's summary, and whether the provider withheld the reasoning. A text
 *  that is absent or empty is null. */
export function readReasoning(block: ReasoningContent | ReasoningContentV2): {
  reasoning: string | null;
  summary: string | null;
  redacted: boolean;
} {
  if (isVersion2(block)) {
    const text = block.text || null;
    return {
      reasoning: block.form === "full" ? text : null,
      summary: block.form === "summary" ? text : null,
      redacted: block.form === "redacted",
    };
  }
  // A block still being produced can lack a field, so each is read as absent unless it is set.
  return { reasoning: block.reasoning || null, summary: block.summary || null, redacted: block.redacted === true };
}

function isVersion2(block: ReasoningContent | ReasoningContentV2): block is ReasoningContentV2 {
  return typeof block["form"] === "string";
}
export interface ToolContent extends EntityData {
  readonly type: "tool_use";
  readonly id: string;
  readonly name: string;
  /** The call's arguments; null only in a rollout still being produced, before they are known. */
  readonly input: DataMap | null;
  readonly parse_error: string | null;
}
export type ContentData = TextContent | ReasoningContent | ReasoningContentV2 | ToolContent;

export interface MessageData extends EntityData {
  readonly role: "system" | "user" | "assistant" | "tool";
  readonly content: readonly ContentData[];
}
export interface TurnData extends EntityData {
  readonly $type: typeof CONTEXT_TURN | typeof MODEL_TURN;
  readonly messages: readonly MessageData[];
  readonly metadata: MetadataEntries;
}
export type RolloutStatus =
  | (EntityData & { readonly kind: "rollout_completed" })
  | (EntityData & { readonly kind: "rollout_max_turns"; readonly max_turns: number })
  | (EntityData & {
      readonly kind: "rollout_failed";
      readonly failure: EntityData & { readonly category: string; readonly description: string };
    });

/** `initialization` is the initialization's own tagged record, or null if there was none.
 *  A reader names the initialization types it handles. */
export type ChatRolloutData = EntityData & {
  readonly $type: typeof CHAT_ROLLOUT;
  readonly initialization: EntityData | null;
  readonly context_turns: readonly TurnData[];
  readonly model_turns: readonly TurnData[];
  readonly status: RolloutStatus;
  readonly end: (EntityData & { readonly $type: typeof END_ROLLOUT; readonly metadata: MetadataEntries }) | null;
  readonly metadata: MetadataEntries;
};
/** A rollout still being produced (a step's live preview of a `ChatRollout`): how it ends is not
 *  known (`status` is null) until it has ended, and its last model turn may be the one the model is
 *  still generating. */
export type PartialChatRolloutData = EntityData & {
  readonly $type: typeof CHAT_ROLLOUT;
  readonly initialization: EntityData | null;
  readonly context_turns: readonly TurnData[];
  readonly model_turns: readonly TurnData[];
  readonly status: RolloutStatus | null;
  readonly end: ChatRolloutData["end"];
  readonly metadata: MetadataEntries;
};
export interface TranscriptData extends EntityData {
  readonly $type: typeof TRANSCRIPT;
  readonly name: string | null;
  readonly description: string | null;
  readonly messages: readonly MessageData[];
  readonly metadata: DataMap;
}
export interface TranscriptGroupData extends EntityData {
  readonly $type: typeof TRANSCRIPT_GROUP | typeof AGENT_RUN;
  readonly name: string | null;
  readonly description: string | null;
  readonly transcripts: readonly TranscriptData[];
  readonly groups: readonly TranscriptGroupData[];
  readonly metadata: DataMap;
}
export interface SystemMessageData extends EntityData {
  readonly $type: typeof SET_SYSTEM_MESSAGE;
  readonly message: MessageData;
}
export type BehaviorData = ChatRolloutData | TranscriptData | TranscriptGroupData | SystemMessageData;
/** The behaviors types a step can preview while still producing them: what a host hands a
 *  `PartialEntityPanel` or `PartialEntityInline` renderer of behaviors, fields not yet known null. */
export type PartialBehaviorData = EntityData & {
  readonly $type: typeof CHAT_ROLLOUT | typeof TRANSCRIPT | typeof TRANSCRIPT_GROUP | typeof AGENT_RUN;
};
