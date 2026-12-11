# Product

<!-- impeccable:product-schema 1 -->

## Platform

desktop (GTK 4 + libadwaita on Linux)

## Users
Developers who live in Claude Code and run several sessions across many project folders at once, on a tiling Linux desktop (Hyprland/Omarchy-style setups as well as GNOME). They switch between reading long agent replies, approving actions and jumping back into older conversations.

## Product Purpose
A native window around the real `claude` CLI: every session organised by project, readable as a rich chat or as the full terminal UI, with nothing from Claude Code lost. Success means the user never opens a bare terminal to run Claude Code again.

## Positioning
It drives the actual CLI over the same protocol as the official IDE extension and can drop to the real TUI for the same conversation at any moment; it is not a re-implementation and not a web wrapper.

## Operating Context
Used all day next to a terminal and an editor, often on a dark tiling desktop, keyboard first. Sessions run long; the user glances at several tabs to see which one needs them.

## Capabilities and Constraints
Chat and terminal views per session, project-grouped session list, permission/question/plan prompts, folder trust gate, image paste, slash and @file completion. Must stay light (native widgets, no HTML engine) and follow the user's desktop fonts where it makes sense.

## Brand Commitments
Name: Atrium. Icon: an atrium seen from above, indigo roof sloping toward a warm lit opening holding the agent prompt. Personality: technical and recognisable, with the quality and warmth of the Claude app but a character of its own.

## Evidence on Hand
Real session titles, project folders and git state on the user's machine. No testimonials, metrics or marketing copy exist; do not invent any.

## Product Principles
- The work is the interface: show real sessions, folders and repository state, never placeholder or marketing text.
- Quiet until it needs you: state (working, waiting, failed) is the loudest thing on screen.
- Keyboard first, mouse friendly: every action reachable from the keyboard and its shortcut visible where it is used.
- Native, not themed-over: standard GTK controls and behaviour; identity comes from type, colour and one signature move.
- Nothing that reads as generated: no emoji, no decorative separators, no generic suggestions, no card grids.

## Accessibility & Inclusion
Text contrast at WCAG AA in light and dark; respect reduced-motion; every icon-only control has an accessible name.
