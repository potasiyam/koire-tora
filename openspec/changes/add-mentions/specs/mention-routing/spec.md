# Spec Delta

## Purpose

Recipients named in a message body are parsed once, at write time, and stored
in a normalized form that every reader sees.

## ADDED Requirements

### Requirement: Mentions are stored at write time
`POST /api/messages` SHALL parse `@name` recipients from the body and store
them on the message as `mentions`. It SHALL store the body verbatim. It
SHALL keep unknown names; it SHALL NOT resolve, expand or drop them.
Duplicate names SHALL be removed case-insensitively, keeping the first
spelling. Every message read SHALL include `mentions` (an empty list when
there are none).

#### Scenario: A mention is stored
- **WHEN** a message with body `@blue please review` is posted
- **THEN** the stored message has `mentions: ["blue"]` and the body is unchanged

#### Scenario: Names are compared case-insensitively
- **WHEN** a message with body `@Blue @blue` is posted
- **THEN** the stored message has `mentions: ["Blue"]`

#### Scenario: Unknown names are kept
- **WHEN** a message mentions `@nobody-here`
- **THEN** `mentions` contains `nobody-here`

#### Scenario: Old messages read as empty
- **WHEN** a message stored before this change is read
- **THEN** its `mentions` is `[]`

### Requirement: Code fences and quoted lines are ignored
A mention SHALL be ignored when it sits inside a fenced code block or on a
line whose first non-space character is `>`. A fence opens on a leading run
of three or more backticks or tildes and closes only on a later run of the
same character at least as long as the opening run; an unclosed fence
ignores everything after it.

#### Scenario: Fenced mention
- **WHEN** the body is "```\n@blue\n```" and nothing else
- **THEN** `mentions` is `[]`

#### Scenario: A shorter closing run does not close
- **WHEN** the body opens with four backticks, then has three, then `@blue`
- **THEN** `mentions` is `[]` (the three-backtick line is content)

#### Scenario: Quoted mention
- **WHEN** the body is "> @blue said hi"
- **THEN** `mentions` is `[]`

#### Scenario: Mention after a closed fence
- **WHEN** the body opens a fence, closes it, then writes `@blue`
- **THEN** `mentions` is `["blue"]`

### Requirement: @all needs an explicit broadcast
`@all` SHALL be recognized in any case and stored as `all` only when the
request sets `broadcast=true`. Without that flag it SHALL NOT appear in
`mentions` and the message SHALL carry the tag `warning:broadcast-required`,
so a consumer that fans out on `all` cannot run by accident.

#### Scenario: Broadcast allowed
- **WHEN** a message with body `@all standup in 5` is posted with `broadcast=true`
- **THEN** `mentions` is `["all"]` and no broadcast warning tag is added

#### Scenario: Broadcast not allowed
- **WHEN** the same message is posted without `broadcast`
- **THEN** `mentions` is `[]` and its tags include `warning:broadcast-required`
