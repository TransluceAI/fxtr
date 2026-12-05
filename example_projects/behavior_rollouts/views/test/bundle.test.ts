// @vitest-environment node
// This package builds into a view bundle a shell can load: build it with its own Vite config into
// a temporary directory, import the module, and call the factory with this process's shared
// modules. The renderers come back as the source declares them, and they use the shell's instances
// (a renderer's slot is the very object the shell's fxtr-view declares).

import { mkdtemp, readFile, rm } from "node:fs/promises";
import { tmpdir } from "node:os";
import path from "node:path";
import { pathToFileURL } from "node:url";
import * as fxtrView from "fxtr-view";
import { VIEW_API_VERSION, VIEW_BUNDLE_MANIFEST_FILENAME, type EntityData, type JsonValue, type ViewBundleFactory, type ViewBundleManifest } from "fxtr-view";
import { TEXT_ENTITY, TRANSCRIPT } from "fxtr-view-behaviors";
import { dispatchRegistry, renderersFor } from "fxtr-view-shell-util";
import { PassthroughEntityLinkImpl } from "fxtr-view-shell-util/testing";
import * as jotai from "jotai";
import * as react from "react";
import { renderToStaticMarkup } from "react-dom/server";
import * as jsxRuntime from "react/jsx-runtime";
import { build } from "vite";
import { afterAll, beforeAll, describe, expect, it } from "vitest";
import { rolloutRenderers } from "../src/index";

const PACKAGE = path.resolve(__dirname, "..");

describe("the view bundle", () => {
  let outDir: string;
  beforeAll(async () => {
    outDir = await mkdtemp(path.join(tmpdir(), "behavior_rollouts-views-"));
    await build({ root: PACKAGE, configFile: path.join(PACKAGE, "vite.config.ts"), configLoader: "runner", logLevel: "silent", build: { outDir } });
  }, 60_000);
  afterAll(async () => {
    await rm(outDir, { recursive: true, force: true });
  });

  it("has a manifest at the contract's version", async () => {
    const manifest = JSON.parse(await readFile(path.join(outDir, VIEW_BUNDLE_MANIFEST_FILENAME), "utf8")) as ViewBundleManifest;
    expect(manifest.apiVersion).toBe(VIEW_API_VERSION);
    expect(manifest.module).toBe("bundle.js");
  });

  it("loads with the shared modules and returns the package's renderers", async () => {
    const module = (await import(pathToFileURL(path.join(outDir, "bundle.js")).href)) as { default: ViewBundleFactory };
    const bundle = module.default({ react, "react/jsx-runtime": jsxRuntime, jotai, "fxtr-view": fxtrView });
    expect(bundle.renderers.map((r) => [r.slot.debugName, r.subjectType, r.id])).toEqual(
      rolloutRenderers.map((r) => [r.slot.debugName, r.subjectType, r.id]),
    );
    const slots = new Set([fxtrView.EntityPanel, fxtrView.EntityInlineLink, fxtrView.EntityHoverPreview, fxtrView.InvocationPanel, fxtrView.PartialEntityPanel, fxtrView.PartialEntityInline]);
    expect(bundle.renderers.every((r) => slots.has(r.slot))).toBe(true);
  });

  it("renders JSON text and tool results with the version 4 shell exports", async () => {
    const module = (await import(pathToFileURL(path.join(outDir, "bundle.js")).href)) as { default: ViewBundleFactory };
    expect(fxtrView).not.toHaveProperty("parseJsonObjectOrList");
    expect(fxtrView).not.toHaveProperty("formatJsonToRead");
    const bundle = module.default({ react, "react/jsx-runtime": jsxRuntime, jotai, "fxtr-view": fxtrView });
    const registry = dispatchRegistry(bundle.renderers);
    const show = (entity: EntityData) => {
      const [renderer] = renderersFor(registry, fxtrView.EntityPanel, entity.$type);
      const shell: fxtrView.ViewShell = {
        useEntity: () => ({ status: "loaded", value: entity }),
        EntityLinkImpl: PassthroughEntityLinkImpl,
      };
      return renderToStaticMarkup(react.createElement(fxtrView.ViewShellProvider, {
        shell,
        children: react.createElement(renderer!.Component, {
          id: new fxtrView.EntityID("test"),
          storage: jotai.atom<JsonValue>(null),
        }),
      }));
    };

    const text = show({ $type: TEXT_ENTITY, text: '{"text_probe":123}' });
    expect(text).toMatch(/<pre\b/);
    expect(text).toContain("text_probe");
    const transcript = show({
      $type: TRANSCRIPT, name: null, description: null, metadata: {},
      messages: [{
        $type: "org.transluce.behaviors.ToolMessage.v1", role: "tool", tool_call_id: "call",
        content: [{ $type: "org.transluce.behaviors.ContentText.v1", type: "text", text: '{"tool_probe":123}' }],
      }],
    });
    expect(transcript).toMatch(/<pre\b/);
    expect(transcript).toContain("tool_probe");
  });
});
