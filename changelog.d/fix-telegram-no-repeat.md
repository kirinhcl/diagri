### Fixed

- When one Telegram chat refuses a message, the chats that accepted it no longer get it again with every retry. Only the chats that have not accepted it are tried again. After a restart of DiAGRI, a message that still waits for a chat can reach the others once more.
