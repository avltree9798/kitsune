class Input:
    def __init__(self, label, type="text"):
        self.label, self.type = label, type

    def render(self):
        return lambda data: f"<label>{data['label']}<input type='{data['type']}'></label>"
