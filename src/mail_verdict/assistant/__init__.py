"""
The assistant: a model that reads and changes a person's mail, calendar,
contacts, orders and rules through tools, in chats stored on the server.

- policy.py -- which kinds of change wait for a yes
- announce.py -- the live events a chat's changes go out as
- secrets.py -- the values typed into a chat's key fields
- tools/ -- what the model may ask for

The wire shapes are api/assistant_schemas.py, the routes api/assistant.py.
"""
