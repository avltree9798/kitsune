class UserCard:
    """A class component found by convention: ``<x-user-card>`` is ``app.view.components.user_card.UserCard``."""

    def __init__(self, name, role="member"):
        self.name = name
        self.role = role

    def initials(self):
        return "".join(part[0] for part in self.name.split()).upper()

    def render(self):
        return "<div {{ attributes.merge({'class': 'card'}) }}>{{ initials() }} {{ name }} ({{ role }}){{ slot }}</div>"
