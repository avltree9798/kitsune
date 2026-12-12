from kitsune.facades import Shokunin
from kitsune.console.commands.core import PROVERBS
import random


@Shokunin.command("proverb", description="Display a Japanese proverb")
def proverb(command):
    kanji, romaji, meaning = random.choice(PROVERBS)
    command.info(f"{kanji}  {romaji}: {meaning}")
