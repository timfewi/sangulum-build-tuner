import { readFileSync, realpathSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

const candidates = { try_2: 2, try_4: 4, try_fresh: 1 };
const terminal = ["confirm", "stop"];
const actions = [...Object.keys(candidates), ...terminal];
const same = (a, b) => JSON.stringify(a) === JSON.stringify(b);
const uint = (n, max, min = 1) =>
  Number.isSafeInteger(n) && n >= min && n <= max;
const callId = (i) => `call-${i + 1}`;
const text = (value) => [{ type: "text", text: JSON.stringify(value) }];

function check(ok) {
  if (!ok) throw new Error("protocol error");
}

function fields(obj, keys) {
  check(obj && typeof obj === "object" && !Array.isArray(obj));
  check(
    Object.keys(obj).length === keys.length &&
      keys.every((k) => Object.hasOwn(obj, k)),
  );
}

function stop(message, code = 1) {
  process.stderr.write(`${message}\n`);
  process.exit(code);
}

const fail = () => stop("protocol error");
const expire = () => stop("deadline exceeded");
let deadline = 74_500;
let timer;

function arm(limit) {
  deadline = Math.min(deadline, limit);
  clearTimeout(timer);
  if (performance.now() >= deadline) expire();
  timer = setTimeout(expire, Math.ceil(deadline - performance.now()));
}

async function load() {
  const [major, minor] = process.versions.node.split(".").map(Number);
  check(major > 22 || (major === 22 && minor >= 19));
  check(
    process.permission &&
      process.argv.length === 2 &&
      !Object.keys(process.env).length,
  );
  const entry = fileURLToPath(import.meta.url);
  const modules = join(dirname(entry), "node_modules");
  const root = realpathSync(modules);
  const reads = [...new Set([entry, modules, root])].map(
    (path) => `--allow-fs-read=${path}`,
  );
  check(
    same(process.execArgv, [
      "--permission",
      "--no-addons",
      "--disable-proto=throw",
      ...reads,
    ]),
  );
  for (const name of [
    "@earendil-works/pi-agent-core",
    "@earendil-works/pi-ai",
  ]) {
    const pkg = JSON.parse(
      readFileSync(join(root, name, "package.json"), "utf8"),
    );
    check(pkg.name === name && pkg.version === "0.99.2");
    check(
      fileURLToPath(import.meta.resolve(name)) ===
        join(root, name, "dist/index.js"),
    );
  }
  const { Agent } = await import("@earendil-works/pi-agent-core");
  const { Type, createAssistantMessageEventStream } = await import(
    "@earendil-works/pi-ai"
  );
  return { Agent, Type, createAssistantMessageEventStream };
}

async function receive(input, op) {
  let bytes = Buffer.alloc(0);
  while (!bytes.includes(10)) {
    const chunk = await input.next();
    check(!chunk.done && bytes.length + chunk.value.length <= 1024);
    bytes = Buffer.concat([bytes, chunk.value]);
  }
  check(
    bytes.indexOf(10) === bytes.length - 1 && !process.stdin.readableLength,
  );
  const line = new TextDecoder("utf-8", {
    fatal: true,
    ignoreBOM: true,
  }).decode(bytes.subarray(0, -1));
  const frame = JSON.parse(line);
  check(JSON.stringify(frame) === line && frame.op === op);
  fields(frame, op === "choice" ? ["op", "action", "tokens"] : ["op", "value"]);
  return frame;
}

async function send(frame) {
  if (performance.now() >= deadline) expire();
  const line = JSON.stringify(frame) + "\n";
  check(Buffer.byteLength(line) <= 2048 && !process.stdin.readableLength);
  await new Promise((resolve) =>
    process.stdout.write(line, (error) => (error ? fail() : resolve())),
  );
}

function observe(value, calls, values) {
  fields(value, ["objective", "allowed", "samples", "left", "machine", "hint"]);
  const { objective, allowed, samples, left, machine, hint } = value;
  const n = calls.length;
  const previous = values.at(-1);
  const remaining = Object.keys(candidates).filter(
    (name) => !calls.includes(name),
  );
  check(
    objective === "incremental" &&
      same(allowed, [remaining, [...remaining, ...terminal], terminal][n]),
  );
  check(
    Array.isArray(machine) &&
      machine.length === 3 &&
      uint(machine[0], 256) &&
      machine.slice(1).every((mib) => uint(mib, 1_048_576)),
  );
  check(
    hint === null ||
      (Array.isArray(hint) &&
        hint.length === 3 &&
        [0, 1, 2, 4].includes(hint[0]) &&
        hint.slice(1).every((ms) => uint(ms, 75_000)) &&
        hint[1] + hint[2] <= 75_000),
  );
  check(Array.isArray(samples) && samples.length === [1, 2, 4][n]);
  check(
    Array.isArray(left) &&
      left.length === 3 &&
      left[0] === 3 - n &&
      left[1] === 10 - samples.length &&
      uint(left[2], 75_000),
  );
  const prefix = previous?.samples ?? [];
  check(same(samples.slice(0, prefix.length), prefix));
  const added = samples.slice(prefix.length);
  const strategy = candidates[calls.at(-1)];
  check(
    same(
      added.map((row) => row[0]),
      [[0], [strategy], [0, strategy]][n],
    ),
  );
  let spent = 0;
  for (const row of added) {
    check(
      Array.isArray(row) &&
        row.length === 6 &&
        uint(row[1], 75_000) &&
        uint(row[2], 75_000) &&
        uint(row[3], 19_200_000, 0) &&
        row.slice(4).every((mib) => uint(mib, 1_048_576)),
    );
    spent += row[1] + row[2];
  }
  check(left[2] + spent <= (previous?.left[2] ?? 75_000));
  if (previous)
    check(same(machine, previous.machine) && same(hint, previous.hint));
  arm((previous ? performance.now() : 0) + left[2]);
  values.push(value);
}

export function project(messages, declarations, calls, values) {
  const [system, user, ...turns] = messages;
  check(
    same(system, {
      role: "system",
      content: "",
      toolsAdded: declarations,
      timestamp: 0,
    }),
  );
  fields(user, ["role", "content", "timestamp"]);
  check(
    user.role === "user" &&
      same(user.content, text(values[0])) &&
      turns.length === 2 * calls.length,
  );
  check(
    values.length === calls.length + Number(!terminal.includes(calls.at(-1))),
  );
  const events = [{ role: "user", value: JSON.parse(user.content[0].text) }];
  for (const [i, name] of calls.entries()) {
    const assistant = turns[2 * i];
    const result = turns[2 * i + 1];
    check(
      values[i].allowed.includes(name) &&
        assistant.role === "assistant" &&
        assistant.stopReason === "toolUse" &&
        assistant.thinkingLevel === "off" &&
        !assistant.errorMessage,
    );
    check(
      same(assistant.content, [
        { type: "toolCall", id: callId(i), name, arguments: {} },
      ]),
    );
    check(
      result.role === "toolResult" &&
        result.isError === false &&
        result.details === null &&
        result.usage === undefined &&
        result.toolCallId === callId(i) &&
        result.toolName === name,
    );
    if (terminal.includes(name)) {
      check(i === calls.length - 1 && same(result.content, []));
    } else {
      check(
        Object.hasOwn(candidates, name) &&
          same(result.content, text(values[i + 1])),
      );
      events.push(
        { role: "assistant", action: assistant.content[0].name },
        { role: "tool", value: JSON.parse(result.content[0].text) },
      );
    }
  }
  return events;
}

async function main() {
  arm(deadline);
  const { Agent, Type, createAssistantMessageEventStream } = await load().catch(
    () => stop("runtime unavailable", 2),
  );
  const input = process.stdin[Symbol.asyncIterator]();
  const calls = [];
  const values = [];
  observe((await receive(input, "begin")).value, calls, values);
  const cost = { input: 0, output: 0, cacheRead: 0, cacheWrite: 0 };
  const model = {
    id: "ipc",
    name: "ipc",
    api: "ipc",
    provider: "ipc",
    baseUrl: "",
    input: ["text"],
    reasoning: false,
    contextWindow: 4096,
    maxTokens: 64,
    cost,
  };
  let issued;
  let finished;

  async function streamFn(_, context) {
    const index = calls.length;
    check(!issued && !finished && index < 3 && values.length === index + 1);
    await send({
      op: "model",
      events: project(context.messages, declarations, calls, values),
    });
    const { action: name, tokens } = await receive(input, "choice");
    check(
      values[index].allowed.includes(name) && uint(tokens, model.maxTokens),
    );
    issued = { type: "toolCall", id: callId(index), name, arguments: {} };
    const message = {
      role: "assistant",
      api: model.api,
      provider: model.provider,
      model: model.id,
      usage: {
        ...cost,
        output: tokens,
        totalTokens: tokens,
        cost: { ...cost, total: 0 },
      },
      stopReason: "toolUse",
      content: [issued],
      timestamp: Date.now(),
    };
    const stream = createAssistantMessageEventStream();
    stream.push({ type: "start", partial: { ...message, content: [] } });
    stream.push({ type: "toolcall_start", contentIndex: 0, partial: message });
    stream.push({
      type: "toolcall_delta",
      contentIndex: 0,
      delta: "{}",
      partial: message,
    });
    stream.push({
      type: "toolcall_end",
      contentIndex: 0,
      toolCall: issued,
      partial: message,
    });
    stream.push({ type: "done", reason: "toolUse", message });
    return stream;
  }

  const declarations = actions.map((name) => ({
    name,
    description: name,
    parameters: Type.Object({}, { additionalProperties: false }),
  }));
  const tools = declarations.map((declaration) => ({
    ...declaration,
    label: declaration.name,
    async execute(id, args) {
      const { name } = declaration;
      check(issued?.id === id && issued.name === name && !finished);
      fields(args, []);
      issued = undefined;
      calls.push(name);
      await send({ op: "tool", action: name });
      if (terminal.includes(name)) {
        finished = name;
        return { content: [], details: null, terminate: true };
      }
      observe((await receive(input, "observed")).value, calls, values);
      return { content: text(values.at(-1)), details: null };
    },
  }));
  const agent = new Agent({
    initialState: { model, tools, thinkingLevel: "off", systemPrompt: "" },
    streamFn,
    toolExecution: "sequential",
  });
  await agent.prompt(JSON.stringify(values[0]));
  check(
    finished &&
      !issued &&
      !agent.state.errorMessage &&
      !agent.state.isStreaming,
  );
  check(
    calls.length >= 2 &&
      calls.length === values.length &&
      agent.state.pendingToolCalls.size === 0,
  );
  project(agent.state.messages, declarations, calls, values);
  await send({ op: "done", action: finished });
}

if (import.meta.main ?? process.argv[1] === fileURLToPath(import.meta.url)) {
  process.on("uncaughtException", fail);
  process.on("unhandledRejection", fail);
  main().then(() => process.exit(0), fail);
}
