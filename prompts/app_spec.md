# APP_SPEC.MD - To-Do List Website Specifications

## General Information

- **Name:** To-Do List Website
- **One-sentence purpose:** Website for managing and organizing things to do
- **Primary users:** Students, office workers

## Technology Stack

### Frontend:

- **Framework:** React with Vite
- **Styling:** Tailwind CSS
- **Text Editor:** Tiptap for inline rich text formatting (bold, italic, colors)
- **State Management:** Zustand for global state management (tasks, groups, UI state)
- **Drag and Drop:** @dnd-kit/core and @dnd-kit/sortable for drag-to-reorder and dropping tasks onto groups
- **Port:** Only launch on port 5173

### Backend:

- **Runtime:** Node.js with Express
- **Database:** SQLite with better-sqlite3
- **Port:** Only launch on port 3001

### Communication:

- **API:** RESTful endpoints

## Prerequisites

### Environment Setup:

- Base frontend setup exists, but you MUST install any required additional frontend dependencies (e.g., Tiptap, Axios, UI icons) via pnpm
- Backend code goes in /server directory
- Install backend dependencies as needed via pnpm

## Core Features

### Settings:

- Button to add a task
- Text input window
- Task appears in the to-do list with appropriate animation
- Dark or Light screen
- Font size
- To-do list reset

### Task Complete:

- Button for completing task
- Appropriate animation when task completed

### Task Delete:

- Button for deleting task
- Appropriate animation when task deleted

### Task Group:

- A "New group" button creates a new, empty task group named "New Group"
- A newly created group shows its name as an inline text input, pre-focused, so the user can name it right away
- Tasks can be added to an existing group: dragging a task that is not in any group onto that group and releasing it adds the task to the group immediately
- When a task is added to a group, the group's progress bar and completed count include it right away
- Task group is a sublist in the overall to-do list
- Button for deleting task group
- Button for completing all tasks in the group at once
- Progress bar for how many tasks completed

### Text Style:

- Button for text styling
- Font family choice
- Font color choice
- Bold or italic styling
- Reset style button

## Database Scema:

### Task:

- id (Primary Key), name, contents (HTML string from Tiptap)
- is_completed (Boolean), is_deleted (Boolean)
- group_id (Foreign Key referencing task_group.id, nullable)
- position_index (Integer, for drag-and-drop ordering)

### Task Group:

- id (Primary Key), name, is_deleted (Boolean)
- position_index (Integer, for drag-and-drop ordering)

## API Endpoints Summary:

### Tasks:

- GET /api/tasks : Fetch all active (non-deleted) tasks and task groups
- POST /api/tasks : Create a new task
- PUT /api/tasks/:id : Update a task (content, styling, completion status, reordering)
- PUT /api/tasks/:id/group : Assign or remove a task from a group
- DELETE /api/tasks/:id : Soft delete a task (set is_deleted = true)

### Groups:

- POST /api/groups : Create a new task group
- PUT /api/groups/:id : Update group name or reorder
- PUT /api/groups/:id/complete : Mark all tasks sharing this group_id as complete
- DELETE /api/groups/:id : Delete a group (soft delete via is_deleted = true). By default, tasks previously in the group are ungrouped (group_id set to null) rather than deleted. Accepts an optional query param ?mode=ungroup|delete to control this behavior, defaulting to ungroup.

## UI Layout:

### Main structure:

- Main screen with a sidebar layout: sidebar (add task, settings), main (to-do list, sublists)

### Sidebar Left:

- Add task
- Settings

### Main Area:

- Website title
- Task input bar(appears from an icon when clicking "add task")
- Task list
- Sublists inside the list

## Design system:

### Color Palette:

- Primary: Purple accent
- Background: White (light mode), Dark gray (#1A1A1A dark mode)
- Surface: Light gray (#F5F5F5 light), Darker gray (#2A2A2A dark)
- Text: Near black (#1A1A1A light), Off-white (#E5E5E5 dark)
- Borders: Light gray (#E5E5E5 light), Dark gray (#404040 dark)

### Typography:

- Sans-serif system font stack (Inter, SF Pro, Roboto, system-ui)
- Headings: font-semibold
- Body: font-normal, leading-relaxed
- Task text: text-base (16px), comfortable line-height

### Components

#### Task input:

- Default: lightbulb icon in a circle
- Task input initiated: circle expands into an input bar that grows vertically if text wraps
- Rich Text Menu: Tiptap floating menu (Bubble Menu) appears above the input bar when text is
  selected, allowing bold, italic, font family, and color choices
- Input bar specifications: confirm button on the right side, close button on the left side

#### Buttons:

- Primary: Purple background, white text, rounded
- Secondary: Border style with hover fill
- Icon buttons: Square with hover background
- Disabled state: Reduced opacity, no pointer events

#### Task:

- Check box on the left
- Trashbin icon on the right

#### Group naming prompt:

- When a group is created with the "New group" button, a small
  inline text input appears in place of the new group's header, pre-focused,
  prompting the user to name the group
- Confirm button (or Enter key) saves the name; the group keeps its default
  name ("New Group") if the user dismisses without entering one

### Animations:

- Smooth transitions (150-300ms)
- Lightbulb icon shakes when hovered
- Cross off animation when task complete
- Slide in for sidebar
- Task disappear when deleted, all other tasks
  slide in from the bottom to fill space
- Task grouping animation
- Task dragging and moving animation

## Key Interactions:

### Task Input:

1. User presses "Add task" or lightbulb icon
2. Lightbulb icon converts into an input bar
3. User inputs the tasks
4. User chooses the style of the text
5. User presses confirm right of the input bar
   or Enter key
6. New task slides into the list
7. User closes the input bar

### Task Completion:

1. User clicks on the checkbox to the left of a task
2. The task name crosses off

### Task Deletion:

1. User clicks on the trashbin icon to the right of a task
2. The task disappears
3. Other tasks slide upwards to fill the space

### Task Grouping:

1. User presses the "New group" button
2. A new group named "New Group" appears, with its name ready to edit
3. User types a group name and presses Enter (or leaves the default name)
4. User may add tasks to the group:
   1. User holds a task that is not in a group and drags it onto the group (anywhere on the group, including its header and its tasks)
   2. User releases the task and it joins the group immediately
   3. The task appears in the group's sublist, the progress bar counts it, and it is still in the group after a page reload

### Task Rearrangement:

1. User holds a task
2. User drags the task to a different place in the list
3. User releases the hold on the task
4. Task relocated to the new place

## Technical Specifications:

### Content Security:

- Task content is stored and rendered as HTML. All HTML must be
  sanitized before being rendered on the frontend to prevent stored XSS.
  Sanitize on render, not just on save, so old data stays safe even
  if the save-time sanitizer is ever bypassed or changed.
- The backend must not trust client-provided HTML as safe; treat it as
  untrusted input regardless of frontend sanitization.

### Text Style Options:

- Font family choices (fixed list, exposed in the Tiptap Bubble Menu):
  Inter, Georgia, "Courier New", "Comic Sans MS", system-ui
- Font color choices (fixed palette, not a free color picker):
  #1A1A1A (default/black), #DC2626 (red), #EA580C (orange),
  #16A34A (green), #2563EB (blue), #9333EA (purple)
- Bold and italic are standard Tiptap marks, toggled independently
- "Reset style" clears bold, italic, font family, and color back to defaults
  without altering the task's text content

### Input Validation:

- A task cannot be created with empty or whitespace-only text; the confirm
  button is disabled (or shows an inline error) until valid text is entered
- A group name left blank on dismiss defaults to "New Group" per
  ###group_naming_prompt:
  ; whitespace-only input is treated as blank
- Task and group names are trimmed of leading/trailing whitespace before
  being saved

### Animation Implementation:

- All animations (task add/remove/reorder, grouping, sidebar slide-in,
  completion cross-off) are implemented with CSS transitions/keyframes
  or dnd-kit's built-in transform utilities
- Do not introduce an additional animation library beyond what's already
  listed in the technology stack

### Version Control:

- A .gitignore must be present from the first commit, excluding at minimum:
  node*modules/, dist/, .env, and the SQLite database file (e.g. *.db,
  \_.sqlite, \*.sqlite3)
- The SQLite database file itself is never committed; only schema/migration
  code is tracked

### Accessibility Baseline:

- All interactive elements (buttons, checkboxes, inputs) are reachable and operable via keyboard (Tab, Enter, Space)
- All icon-only buttons have an accessible label (aria-label or equivalent)
- Color contrast between text and background meets WCAG AA (4.5:1 for body text) in both light and dark mode

## Implementation Steps:

**1. Project Setup and Database Infrastructure:**

- Initialize React with Vite frontend configured to run strictly on port 5173
- Create Express server structure in /server directory configured to run strictly on port 3001
- Install frontend dependencies (Tiptap, Zustand, @dnd-kit/core, @dnd-kit/sortable, Lucide icons, Axios, Tailwind CSS)
- Install backend dependencies (better-sqlite3, cors, express, dotenv)
- Setup SQLite database connection in /server/db.js
- Create database tables for task and task_group with foreign keys and index ordering
- Configure Tailwind CSS theme with primary purple accent and dark/light mode surface colors

**2. Backend REST API Endpoints:**

- Create GET /api/tasks to fetch active tasks and groups ordered by position_index
- Implement POST /api/tasks to handle task creation with rich text content
- Implement PUT /api/tasks/:id for updates to content, completion, styling, and position
- Implement PUT /api/tasks/:id/group to assign or remove tasks from a group
- Implement DELETE /api/tasks/:id to perform soft deletions (set is_deleted = true)
- Implement POST /api/groups and PUT /api/groups/:id for task group management
- Implement PUT /api/groups/:id/complete to mark all grouped tasks as complete
- Implement DELETE /api/groups/:id to remove a group sublist

**3. Global State Management & App Shell:**

- Build Zustand store (useTaskStore) for tasks, groups, theme, font size, and UI interactions
- Create main layout component with left sidebar and central task display area
- Build sidebar navigation containing "Add task" trigger and settings controls
- Implement Light and Dark theme switching using Tailwind dark classes
- Implement font size adjustment and full to-do list reset state actions

**4. Expandable Task Input & Tiptap Text Editor:**

- Build default circular lightbulb icon button with hover shake animation
- Implement smooth expanding transition converting lightbulb icon into an input bar
- Integrate Tiptap editor inside input bar for dynamic vertical growth on text wrap
- Implement Tiptap Bubble Menu floating bar for bold, italic, font family, and color choices
- Create action buttons (confirm on right, close on left) with Enter key submit trigger

**5. Task Items and Task Group Sublists UI:**

- Build TaskItem component with checkbox on left and trashbin icon on right
- Safely render rich text content generated from Tiptap inside TaskItem
- Implement task completion checkbox with strike-through completion animation
- Create TaskGroup sublist UI component for holding grouped tasks
- Add completion progress bar dynamically calculating completed vs total tasks in group
- Implement "Complete all tasks" and delete group buttons for task groups
- Add a "New group" button that creates an empty group (POST /api/groups) and opens its inline name input

**6. Drag-and-Drop Reordering and Dropping Tasks onto Groups:**

- Wrap main task container with @dnd-kit DndContext and SortableContext
- Implement drag handles and smooth list reordering for individual tasks
- Allow a task that is not in a group to be dropped onto an existing group to add it immediately (assign it with PUT /api/tasks/:id/group)
- Update backend and Zustand state with new group_id and position_index assignments

**7. Animations and UI Polish:**

- Implement slide-in animations for sidebar and newly created tasks
- Implement deletion animation where task disappears and other tasks sliding up
- Add task grouping transition animations
- Configure error boundaries and optimistic UI updates for smooth API interaction
- Perform responsive layout adjustments and final accessibility verification
