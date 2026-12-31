# How to: reach the mesh from NomadNet, and get answers

**Who this is for:** someone with NomadNet who wants to write to people on a
Meshtastic mesh through a MeshForge gateway, and the person who runs that
gateway. One of you can be both.
**Where:** `2. Mesh Networks → Gateway Bridge`
**Status:** written 2026-12-30 from the code and from our own two gateways. No
new user has walked it yet. If a step is wrong, tell us.

> **The short version.** Sending works as soon as NomadNet can hear the
> gateway. **Answers do not come back until the gateway's operator adds your
> address by hand** (step 4), and today nothing on your screen says so. The
> one exception is a gateway on the same box as your NomadNet: its setup
> script already added you.

---

## 1. Install NomadNet in the right version

NomadNet 1.5.2 comes with Reticulum 1.6.2, which does not hear a MeshForge
gateway yet. Install the set that works:

- On a MeshForge box: `bash scripts/install_nomadnet.sh`
- On any other machine with `pipx` (one line):

```bash
pipx install --pip-args="--constraint https://raw.githubusercontent.com/Nursedude/meshforge/main/requirements/nomadnet.txt" nomadnet
```

NomadNet and the gateway must share a Reticulum network. On the same local
network they normally find each other. Anywhere else you need a link, for
example a `TCPClientInterface` in your Reticulum config: ask the operator.

## 2. Turn off the puzzle for senders

A new NomadNet asks every sender to solve a puzzle first, a "stamp". The
gateway is a sender, so each message to you can take seconds to minutes. Close
NomadNet, then look in `~/.nomadnetwork/config`, under `[client]`. If there is a
line `required_stamp_cost`, make it say this; if there is none, nothing to do:

```
required_stamp_cost = None
```

The price: anyone on your Reticulum network can write to you without that work.

## 3. Find the two addresses

An address is 32 characters, `0-9` and `a-f`.

**The gateway's.** It announces itself every 5 minutes as `MeshForge Gateway
(name of the box)`; look for it in NomadNet's network view and start a
conversation. The operator can also read it on the gateway box:
`2. Mesh Networks → Gateway Bridge → Delivery Audit`, the line "This gateway's
address".

**Yours.** Start NomadNet once, then:

```bash
grep 'LXMF Router ready' ~/.nomadnetwork/logfile | tail -1
```

Your address is the 32 characters between `<` and `>`, without those two signs.
Send it to the operator. It is public; it is not a password.

## 4. The operator lets you in (on the gateway box)

There is no screen for this yet. Two lists in
`~/.config/meshforge/gateway.json`, section `"rns"`, decide:

| List | Decides | As installed |
|---|---|---|
| `default_lxmf_destination` | who RECEIVES what is said on the mesh channel | only the NomadNet on this box |
| `bridge_source_identities` | who may SEND onto the mesh | empty = everyone on your Reticulum network |

**Make a copy of the file first.** Then, **so the new user gets answers,** make
the first one a list and add the address. Keep the one that is there:

```json
"default_lxmf_destination": [
  "the address that was already there",
  "the new user's address"
]
```

Put a comma after the `]` only if another line follows it in that section. As
installed, none does.

From then on they receive every text on that channel, not only answers to them.

**Who may send.** Everyone is fine on a network you own. If strangers can
reach your Reticulum network, close it: put every allowed address in
`"bridge_source_identities"` as a list like the one above, and add
`"bridge_source_policy": "enforce"`. Without that second line the list only
takes notes and stops nobody. Once it is closed, a new user must be on BOTH lists.

Check the file. If it does not say OK, do not restart: the gateway refuses to
start with a broken file. The message names the line.

```bash
python3 -m json.tool ~/.config/meshforge/gateway.json > /dev/null && echo OK
```

Then:

```bash
sudo systemctl restart meshforge-gateway
```

> **Running `configure_gateway.sh` again keeps your settings** and says what it
> changes. A single address (not a list) in `default_lxmf_destination` becomes this
> box's own NomadNet. When it changes the file, it leaves a copy beside it, `gateway.json.bak.<date>`.

## 5. Write

In the conversation with the gateway:

| You type | Who gets it |
|---|---|
| `hello all` | everyone on the gateway's mesh channel (`meshforge` as installed) |
| `@!1234abcd hello` | one node only, by its id |
| `@BORG hello` | one node only, by its short name |
| `@everyone hello` | everyone, whatever came before |

A line that starts with `@` and a name is private. **No space after the `@`:**
`@ BORG hello` goes to everyone. If the gateway knows no such node, or
more than one, the message goes nowhere and a "Not sent" reply says why.

**If the gateway has `reply_routing_enabled` on** (it is off as installed): when
someone on the mesh wrote to you ALONE, your next plain message goes back to
them alone, for up to 24 hours, and the gateway tells you so. A message you heard
on the channel does not do this. Start with `@everyone` to write to all.

## 6. What happened to my message?

| You see | It means |
|---|---|
| NomadNet says delivered | the GATEWAY has it. It does not say that anyone on the mesh got it |
| an answer from the mesh | it got there |
| "Not sent: this gateway only accepts messages from senders on its list" | you are not in `bridge_source_identities`. It is said at most once a day |
| "Not sent: this gateway did not have your key yet" | send it again |
| another "Not sent" | the reply says why. At most three an hour, and the third says that it is the last |
| "... is not a command here, and your message did not go to the mesh" | you wrote to the address that only sends you the channel. Write to the gateway's own address |
| nothing at all | cannot tell. Ask the operator whether your address is in `default_lxmf_destination`. Then restart NomadNet: it tells the network your address when it starts, and the gateway cannot answer an address it never heard |

A message from the mesh has the sender in its title: `Name (!node id) via
Meshtastic`.

**Tell people on the mesh to answer on the channel.** A private message to the
gateway's radio does not reach you as installed, and they are not told.

**Another address, "MeshForge Meshtastic Broadcast":** some gateways offer it.
Write `subscribe` to it and it sends you what is said on the channels its
operator chose, without step 4; write `channels` to see which. You
cannot write to the mesh through it: it knows only `subscribe`, `unsubscribe`,
`channels` and `help`, and any other word gets no answer.
