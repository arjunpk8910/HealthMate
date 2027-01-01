from unicodedata import category

from django.core.exceptions import ValidationError


class PasswordComplexityValidator:
    def validate(self, password, user=None):
        categories = {category(char) for char in password}
        # Unicode uppercase letters, lowercase letters and decimal digits.
        has_letters_and_digit = {"Lu", "Ll", "Nd"} <= categories
        # Only punctuation and symbols qualify, excluding spaces and controls.
        has_special = any(kind.startswith(("P", "S")) for kind in categories)
        if not (has_letters_and_digit and has_special):
            raise ValidationError(self.get_help_text(), code="password_missing_character_type")

    def get_help_text(self):
        return (
            "Your password must include an uppercase letter, a lowercase letter, "
            "a number, and a special character such as !, # or _."
        )
