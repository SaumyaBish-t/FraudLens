// Local Fabric 2.5 network for FraudLens: Microfab (orderer + one peer per org, no TLS) plus the
// chaincode running as a service (CCaaS) in its own container on the same Docker network.
//
//   node --experimental-strip-types network/fabric.ts up       start Microfab, write org identities
//   node --experimental-strip-types network/fabric.ts deploy   bundle + install + approve + commit chaincode, start it
//   node --experimental-strip-types network/fabric.ts down     remove containers (ledger state is lost)
//   node --experimental-strip-types network/fabric.ts status
//
// Identities and the connection profile land in network/_cfg/ (gitignored). The gateway reads them
// when LEDGER_IMPL=fabric.
import { execFileSync } from "node:child_process";
import { createHash } from "node:crypto";
import { mkdirSync, readFileSync, rmSync, writeFileSync, existsSync } from "node:fs";
import { dirname, join, resolve } from "node:path";
import { fileURLToPath } from "node:url";

export const ORGS = ["BankA", "BankB", "CoopBank", "BankC", "BankD", "Regulator", "LEA"] as const;
export const CHANNEL = "fraudlens";
export const CC_NAME = "fraudlens";
const MICROFAB = "fraudlens-microfab";
const CC_HOST = "fraudlens-cc";
const NET = "fraudlens";
const IMAGE = "ghcr.io/hyperledger-labs/microfab:latest";
const CC_IMAGE = "node:22-slim";
const PORT = Number(process.env.MICROFAB_PORT ?? 8080);
const DOMAIN = `127-0-0-1.nip.io:${PORT}`;

const here = dirname(fileURLToPath(import.meta.url));
const LEDGER = resolve(here, "..");
export const CFG_DIR = join(here, "_cfg");

const docker = (args: string[], opts: { input?: string; quiet?: boolean } = {}): string =>
  execFileSync("docker", args, { encoding: "utf8", input: opts.input, stdio: ["pipe", "pipe", opts.quiet ? "pipe" : "inherit"] });

const tryDocker = (args: string[]) => {
  try {
    return docker(args, { quiet: true });
  } catch {
    return null;
  }
};

const host = (name: string) => `${name}.${DOMAIN.split(":")[0]}`;
export const peerHost = (org: string) => host(`${org.toLowerCase()}peer-api`);

/** Microfab routes every component through one port by host name; resolve them all to loopback in-container. */
const addHosts = () => ["console", "orderer-api", ...ORGS.map((o) => `${o.toLowerCase()}peer-api`)].flatMap((n) => ["--add-host", `${host(n)}:127.0.0.1`]);

async function components(): Promise<Array<Record<string, string>>> {
  const r = await fetch(`http://127.0.0.1:${PORT}/ak/api/v1/components`, { headers: { Host: `console.${DOMAIN}` } });
  if (!r.ok) throw new Error(`microfab console: HTTP ${r.status}`);
  return (await r.json()) as Array<Record<string, string>>;
}

async function waitReady(timeoutMs = 180_000) {
  const t0 = Date.now();
  for (;;) {
    try {
      const r = await fetch(`http://127.0.0.1:${PORT}/ak/api/v1/health`, { headers: { Host: `console.${DOMAIN}` } });
      if (r.ok) return;
    } catch {
      /* not up yet */
    }
    if (Date.now() - t0 > timeoutMs) throw new Error("microfab did not become ready");
    await new Promise((r) => setTimeout(r, 2000));
  }
}

const b64 = (s: string) => Buffer.from(s, "base64").toString("utf8");

/** Write <org>/msp (admin identity, Fabric MSP layout) and profile.json. */
async function writeIdentities() {
  const comps = await components();
  rmSync(CFG_DIR, { recursive: true, force: true });
  const profile: Record<string, unknown> = { channel: CHANNEL, chaincode: CC_NAME, port: PORT, orgs: {} };
  for (const org of ORGS) {
    const msp = `${org}MSP`;
    const id = comps.find((c) => c.type === "identity" && c.msp_id === msp && /admin$/i.test(c.id));
    const peer = comps.find((c) => c.type === "fabric-peer" && c.msp_id === msp);
    if (!id || !peer) throw new Error(`microfab has no admin identity / peer for ${msp}`);
    const dir = join(CFG_DIR, org, "msp");
    for (const sub of ["signcerts", "keystore", "cacerts", "admincerts"]) mkdirSync(join(dir, sub), { recursive: true });
    writeFileSync(join(dir, "signcerts", "cert.pem"), b64(id.cert));
    writeFileSync(join(dir, "admincerts", "cert.pem"), b64(id.cert));
    writeFileSync(join(dir, "keystore", "key.pem"), b64(id.private_key));
    writeFileSync(join(dir, "cacerts", "ca.pem"), b64(id.ca));
    (profile.orgs as Record<string, unknown>)[msp] = {
      org,
      peer: peerHost(org),
      cert: join(org, "msp", "signcerts", "cert.pem"),
      key: join(org, "msp", "keystore", "key.pem"),
    };
  }
  writeFileSync(join(CFG_DIR, "profile.json"), JSON.stringify(profile, null, 2));
  console.log(`identities for ${ORGS.length} orgs written to ${CFG_DIR}`);
}

async function up() {
  if (!tryDocker(["network", "inspect", NET])) docker(["network", "create", NET]);
  tryDocker(["rm", "-f", MICROFAB]);
  const config = {
    port: 8080,
    endorsing_organizations: ORGS.map((name) => ({ name })),
    channels: [{ name: CHANNEL, endorsing_organizations: [...ORGS], capability_level: "V2_5" }],
    capability_level: "V2_5",
    couchdb: false,
    certificate_authorities: false,
  };
  docker(["run", "-d", "--name", MICROFAB, "--network", NET, "-p", `127.0.0.1:${PORT}:8080`, ...addHosts(),
    "-e", `MICROFAB_CONFIG=${JSON.stringify(config)}`, IMAGE]);
  process.stdout.write("waiting for microfab");
  await waitReady();
  console.log(" ready");
  await writeIdentities();
}

/** Run the peer CLI inside the Microfab container as <org>'s admin. */
function peer(org: string, args: string[]): string {
  return docker(["exec", "-e", `CORE_PEER_LOCALMSPID=${org}MSP`, "-e", `CORE_PEER_MSPCONFIGPATH=/tmp/fl/${org}/msp`,
    "-e", `CORE_PEER_ADDRESS=${peerHost(org)}:8080`, MICROFAB, "peer", ...args]);
}

function bundle() {
  const out = join(LEDGER, "chaincode", "dist", "index.cjs");
  execFileSync(process.execPath, [join(LEDGER, "node_modules", "esbuild", "bin", "esbuild"), join(LEDGER, "chaincode", "src", "index.ts"),
    "--bundle", "--platform=node", "--format=cjs", "--target=node18", `--outfile=${out}`,
    "--external:fabric-contract-api", "--external:fabric-shim"], { stdio: "inherit" });
  return out;
}

export const SIGNATURE_POLICY = `OR(${ORGS.map((o) => `'${o}MSP.member'`).join(",")})`;

async function deploy() {
  if (!existsSync(join(CFG_DIR, "profile.json"))) throw new Error("run `fabric.ts up` first");
  const dist = bundle();
  const digest = createHash("sha256").update(readFileSync(dist)).digest("hex").slice(0, 12);
  const label = `${CC_NAME}_${digest}`;

  // CCaaS package: metadata.json + code.tar.gz{connection.json}; the peer dials the chaincode container.
  docker(["exec", "-u", "root", MICROFAB, "rm", "-rf", "/tmp/fl"]);
  docker(["cp", CFG_DIR, `${MICROFAB}:/tmp/fl`]);
  docker(["exec", "-u", "root", MICROFAB, "chown", "-R", "microfab", "/tmp/fl"]); // docker cp writes as root
  const connection = JSON.stringify({ address: `${CC_HOST}:9999`, dial_timeout: "10s", tls_required: false });
  const metadata = JSON.stringify({ type: "ccaas", label });
  docker(["exec", MICROFAB, "sh", "-c",
    `mkdir -p /tmp/fl/pkg/src && cd /tmp/fl/pkg && printf '%s' '${connection}' > src/connection.json && ` +
    `printf '%s' '${metadata}' > metadata.json && tar -C src -czf code.tar.gz connection.json && ` +
    `tar -czf /tmp/fl/cc.tgz metadata.json code.tar.gz`]);

  const packageId = peer(ORGS[0], ["lifecycle", "chaincode", "calculatepackageid", "/tmp/fl/cc.tgz"]).trim();
  console.log(`package ${packageId}`);
  for (const org of ORGS) {
    const installed = peer(org, ["lifecycle", "chaincode", "queryinstalled", "--output", "json"]);
    if (!installed.includes(packageId)) peer(org, ["lifecycle", "chaincode", "install", "/tmp/fl/cc.tgz"]);
  }

  // (Re)start the chaincode server before approval so the first invoke finds it.
  tryDocker(["rm", "-f", CC_HOST]);
  docker(["run", "-d", "--name", CC_HOST, "--network", NET, "-v", `${LEDGER}:/ledger:ro`, "-w", "/ledger/chaincode",
    CC_IMAGE, "node", "/ledger/node_modules/fabric-shim/cli.js", "server",
    "--chaincode-address", "0.0.0.0:9999", "--chaincode-id", packageId]);

  const committed = tryDocker(["exec", "-e", `CORE_PEER_LOCALMSPID=${ORGS[0]}MSP`, "-e", `CORE_PEER_MSPCONFIGPATH=/tmp/fl/${ORGS[0]}/msp`,
    "-e", `CORE_PEER_ADDRESS=${peerHost(ORGS[0])}:8080`, MICROFAB, "peer", "lifecycle", "chaincode", "querycommitted",
    "-C", CHANNEL, "-n", CC_NAME, "--output", "json"]);
  const sequence = committed ? Number(JSON.parse(committed).sequence) + 1 : 1;
  const common = ["-o", `orderer-api.${DOMAIN}`, "--channelID", CHANNEL, "--name", CC_NAME, "--version", digest,
    "--sequence", String(sequence), "--signature-policy", SIGNATURE_POLICY];
  for (const org of ORGS) peer(org, ["lifecycle", "chaincode", "approveformyorg", ...common, "--package-id", packageId]);
  peer(ORGS[0], ["lifecycle", "chaincode", "commit", ...common,
    ...ORGS.flatMap((o) => ["--peerAddresses", `${peerHost(o)}:8080`])]);

  // The chaincode container cold-starts slowly (node_modules over a bind mount); wait until it answers.
  process.stdout.write("waiting for chaincode");
  for (let i = 0; ; i++) {
    const ok = tryDocker(["exec", "-e", `CORE_PEER_LOCALMSPID=${ORGS[0]}MSP`, "-e", `CORE_PEER_MSPCONFIGPATH=/tmp/fl/${ORGS[0]}/msp`,
      "-e", `CORE_PEER_ADDRESS=${peerHost(ORGS[0])}:8080`, MICROFAB, "peer", "chaincode", "query", "-C", CHANNEL, "-n", CC_NAME,
      "-c", JSON.stringify({ Args: ["org.hyperledger.fabric:GetMetadata"] })]);
    if (ok) break;
    if (i > 60) throw new Error("chaincode did not start; see `docker logs fraudlens-cc`");
    process.stdout.write(".");
    await new Promise((r) => setTimeout(r, 2000));
  }
  console.log(" up");

  const profile = JSON.parse(readFileSync(join(CFG_DIR, "profile.json"), "utf8"));
  writeFileSync(join(CFG_DIR, "profile.json"), JSON.stringify({ ...profile, package_id: packageId, sequence }, null, 2));
  console.log(`chaincode ${CC_NAME} committed on ${CHANNEL} (sequence ${sequence})`);
}

function down() {
  tryDocker(["rm", "-f", CC_HOST]);
  tryDocker(["rm", "-f", MICROFAB]);
  rmSync(CFG_DIR, { recursive: true, force: true });
  console.log("fabric network removed");
}

function status() {
  console.log(docker(["ps", "--filter", `network=${NET}`, "--format", "{{.Names}}\t{{.Status}}"]) || "not running");
}

if (process.argv[1] && import.meta.filename === resolve(process.argv[1])) {
  const cmd = process.argv[2];
  const run: Record<string, () => unknown> = { up, deploy, down, status, components: async () => console.log(JSON.stringify(await components(), null, 1)) };
  if (!run[cmd ?? ""]) {
    console.error("usage: fabric.ts up|deploy|down|status");
    process.exit(2);
  }
  await run[cmd!]!();
}
