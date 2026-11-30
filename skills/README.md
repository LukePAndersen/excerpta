# Skills

One skill that sits on top of the Excerpta connector. It only calls the connector's tools; it never opens a browser.

| Skill | What it does | Tools it relies on |
|---|---|---|
| [`book`](book/SKILL.md) | `/book <book> <request>` (also `/textbook`, `/tb`): **PULL** a problem, example, table, figure or page as printed; **ASK** what the book says (with printed-page citations); **WALK** through a problem step by step; **ANSWER** it with full work. Optional **from an assignment** mode pulls every book reference an assignment lists. | `book_list`, `book_find`, `book_get_pages`, `book_outline`, `book_search`, `book_ask` |

## Before you start

1. Set up Supabase, index at least one book, deploy the server and add it as a connector named `Excerpta` (see the main [README](../README.md#quick-start)).
2. Give each book short `aliases` in its manifest (`"stats"`, `"finance"`) so `/book stats 5.23` resolves.
3. Write per-book guidance in the manifest's `notes` (for example "read problems from the page image"). `book_list` returns it, and the skill follows it.

## Optional: from an assignment

`/book <book> assignment <name>` needs a Canvas LMS connector in the same conversation, such as [Pensum](https://github.com/LukePAndersen/pensum). The skill then reads the assignment's description through that connector and pulls each book reference it cites. Without one, the skill says so and asks you to paste the assignment text or the refs.

## Install

### Claude Code (plugin)

This repo is a plugin marketplace whose plugin contains this skill.

```
/plugin marketplace add LukePAndersen/excerpta
/plugin install excerpta@excerpta
```

Plugin skills are namespaced by the plugin name, so run it as `/excerpta:book` (e.g. `/excerpta:book stats 5.23`). You can also just ask ("pull exercise 5.23 from my stats book", "what does my finance book say about the cost of capital?") and Claude picks the skill from its description.

To try the skill from a local clone without installing: `claude --plugin-dir /path/to/excerpta`.

### claude.ai

```sh
cd skills
zip -r book.zip book
```

Then upload the skill folder as a zip in Claude's skill settings. On claude.ai the skill keeps its plain name (`book`). Ask in plain words, or start a message with `/book stats 5.23`; Claude matches it to the skill's description.

## Tool names in your client

Clients may show the connector's tools with a prefix (for example an `Excerpta` connector's `book_find`). The skill refers to tools by their plain names and works with either form.

## Changing the skill

The skill is a single `SKILL.md` with YAML frontmatter (`name`, `description`) and plain Markdown instructions. Keep it generic: no book titles, people or course names. Book-specific guidance belongs in each book's manifest `notes`.
