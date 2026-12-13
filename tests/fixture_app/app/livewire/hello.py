from kitsune.livewire import Component


class Hello(Component):
    name: str = "world"

    def render(self):
        return "<p>Hello {{ name }}</p>"
