"""
Python-specific language handler.
"""

import re
import ast
import difflib
from typing import List, Tuple, Optional, Dict, Set

from app.utils.logging_utils import logger
from .base import LanguageHandler


class PythonHandler(LanguageHandler):
    """Handler for Python files."""
    
    @classmethod
    def can_handle(cls, file_path: str) -> bool:
        """
        Determine if this handler can process the given file.
        
        Args:
            file_path: Path to the file
            
        Returns:
            True if this is a Python file, False otherwise
        """
        return file_path.endswith('.py')
    
    @classmethod
    def verify_changes(cls, original_content: str, modified_content: str, file_path: str) -> Tuple[bool, Optional[str]]:
        """
        Verify that changes are valid for Python.
        
        Args:
            original_content: Original file content
            modified_content: Modified file content
            file_path: Path to the file
            
        Returns:
            Tuple of (is_valid, error_message)
        """
        # Check if the modified content is valid Python syntax
        try:
            ast.parse(modified_content, filename=file_path)
            
            # Check for duplicate functions (ast.parse already validates syntax,
            # brackets, indentation — no need for redundant manual checks)
            has_duplicates, duplicates = cls.detect_duplicates(original_content, modified_content)
            if has_duplicates:
                return False, f"Duplicate code detected: {', '.join(duplicates)}"
            
            return True, None
        except SyntaxError as e:
            # The file did not parse before the patch and fails the same way
            # after it: the error is the file's, not the patch's.  Refusing
            # here made every fuzzy-placed diff to such a file fail (a file
            # that is not Python under a .py name, or one with a syntax error
            # the diff does not touch).  The C++, Rust and TypeScript handlers
            # excuse pre-existing breakage the same way.
            if cls._same_syntax_error_as_original(original_content, e, file_path):
                logger.warning(
                    f"Python validation for {file_path}: the pre-patch file has the same "
                    f"syntax error ({e.msg}) -- not caused by this patch, accepting.")
                return True, None
            # Python's parser can chase forward on recovery and report a misleading
            # location (e.g. "unterminated triple-quoted string" pointing at an
            # innocent docstring hundreds of lines away). Try to find the real
            # culprit line when the error message suggests chase-forward.
            real_line, real_msg = cls._refine_syntax_error(modified_content, e)
            error_msg = f"Syntax error at line {real_line}, column {e.offset}: {real_msg}"
            logger.error(f"Python syntax validation failed for {file_path}: {error_msg}")
            return False, error_msg
        except Exception as e:
            error_msg = f"Error parsing Python code: {str(e)}"
            logger.error(f"Python validation failed for {file_path}: {error_msg}")
            return False, error_msg
    
    @staticmethod
    def _same_syntax_error_as_original(original_content: str, err: SyntaxError, file_path: str) -> bool:
        """True when ``original_content`` fails to parse with the same message
        on the same line text as ``err``.  The line number is not compared: a
        patch above a pre-existing error moves it."""
        try:
            ast.parse(original_content, filename=file_path)
        except SyntaxError as orig:
            return (orig.msg, (orig.text or "").strip()) == (err.msg, (err.text or "").strip())
        except Exception:  # noqa: BLE001 -- unparseable for another reason: not comparable
            return False
        return False

    @classmethod
    def _refine_syntax_error(cls, content: str, err: SyntaxError) -> Tuple[int, str]:
        """
        Attempt to locate the true source line for a SyntaxError when Python's
        parser has chased forward on recovery. Returns (line, message) with a
        clearer hint when a better candidate is found, else the original values.
        """
        orig_line = err.lineno or 1
        orig_msg = err.msg or "syntax error"
        lines = content.splitlines()
        total = len(lines)

        # Heuristic: "unterminated" messages are the canonical chase-forward case.
        # Also catch "was never closed" variants.
        misleading = (
            "unterminated" in orig_msg.lower()
            or "was never closed" in orig_msg.lower()
        )
        if not misleading or total < 2:
            return orig_line, orig_msg

        # For an unterminated TRIPLE-quoted string the most reliable signal is
        # the delimiter count itself: scan for the line that opens the last
        # unbalanced '"""' / "'''". Prefix bisection is unreliable here because a
        # short prefix can fail to parse for an UNRELATED reason (e.g. a lone
        # 'class C:' fails with "expected an indented block"), which makes the
        # bisect wrongly blame line 1. The delimiter scan points at the actual
        # opening delimiter instead.
        if "unterminated triple-quoted string" in orig_msg.lower():
            delim_line = cls._find_unbalanced_triple_quote(lines)
            if delim_line is not None:
                # Trust the delimiter scan and skip the prefix bisect entirely.
                # The bisect is precisely what mis-blames an innocent earlier line
                # (e.g. 'class C:') for an unterminated string, so it must not run
                # in this case even when the scan agrees with the parser's line.
                hint = (
                    f"{orig_msg} (the unbalanced triple-quote delimiter opens at "
                    f"line {delim_line}: {lines[delim_line-1].strip()!r}. The string "
                    f"was likely bisected by a diff that inserted or dropped a line "
                    f"inside it.)"
                )
                return delim_line, hint

        # Bisect: find the smallest prefix that still fails to parse. That
        # prefix's last statement is almost certainly the real culprit.
        lo, hi = 1, total
        culprit = orig_line
        while lo <= hi:
            mid = (lo + hi) // 2
            prefix = "\n".join(lines[:mid])
            try:
                ast.parse(prefix)
                lo = mid + 1
            except SyntaxError:
                culprit = mid
                hi = mid - 1
            except Exception:
                break

        if culprit != orig_line and culprit < orig_line:
            # "likely" is honest: the bisect can land on a structurally valid line
            # that precedes the real imbalance, so flag the attribution as a hint
            # rather than a definitive location.
            hint = (
                f"{orig_msg} (parser recovery pointed at line {orig_line}; "
                f"likely real issue near line {culprit}: {lines[culprit-1].strip()!r} "
                f"— attribution is heuristic and may be off by a few lines)"
            )
            return culprit, hint
        return orig_line, orig_msg

    @staticmethod
    def _find_unbalanced_triple_quote(lines: List[str]) -> Optional[int]:
        """
        Return the 1-based line number that opens the last unbalanced triple-quote
        delimiter, or None if the count is balanced. Counts '\"\"\"' and \"'''\"
        occurrences across the file; whichever has an odd total identifies an
        unterminated string, and the line carrying its final occurrence is the
        opener that was left dangling. This is a lightweight lexical scan, not a
        full tokenizer, but it is reliable for the common "diff bisected a
        docstring" failure mode.
        """
        last_double = None
        last_single = None
        count_double = 0
        count_single = 0
        for idx, line in enumerate(lines, 1):
            d = line.count('"""')
            s = line.count("'''")
            if d:
                count_double += d
                last_double = idx
            if s:
                count_single += s
                last_single = idx
        if count_double % 2 == 1:
            return last_double
        if count_single % 2 == 1:
            return last_single
        return None

    @classmethod
    def _check_common_issues(cls, original_content: str, modified_content: str) -> List[str]:
        """
        Check for common issues in the modified content.
        
        Args:
            original_content: Original file content
            modified_content: Modified file content
            
        Returns:
            List of issue descriptions
        """
        issues = []
        
        # Check for inconsistent indentation
        if cls._has_inconsistent_indentation(modified_content):
            issues.append("Inconsistent indentation detected")
        
        # Check for unbalanced parentheses/brackets
        if cls._has_unbalanced_delimiters(modified_content):
            issues.append("Unbalanced parentheses, brackets, or braces")
        
        # Check for incomplete function definitions
        if cls._has_incomplete_functions(modified_content):
            issues.append("Incomplete function definitions detected")
        
        return issues
    
    @classmethod
    def _has_inconsistent_indentation(cls, content: str) -> bool:
        """Check for inconsistent indentation."""
        lines = content.splitlines()
        indent_sizes = set()
        
        for line in lines:
            if line.strip() and not line.strip().startswith('#'):
                indent = len(line) - len(line.lstrip())
                if indent > 0:
                    indent_sizes.add(indent)
        
        # Check if we have mixed indentation (e.g., 2 and 4 spaces)
        if len(indent_sizes) > 1:
            # Allow for nested indentation (multiples of the smallest indent)
            smallest = min(indent_sizes) if indent_sizes else 0
            for size in indent_sizes:
                if size % smallest != 0:
                    return True
        
        return False
    
    @classmethod
    def _has_unbalanced_delimiters(cls, content: str) -> bool:
        """Check for unbalanced parentheses, brackets, or braces."""
        # This is a simple check - the AST parser will catch most issues
        stack = []
        pairs = {')': '(', ']': '[', '}': '{'}
        
        for char in content:
            if char in '([{':
                stack.append(char)
            elif char in ')]}':
                if not stack or stack.pop() != pairs[char]:
                    return True
        
        return len(stack) > 0
    
    @classmethod
    def _has_incomplete_functions(cls, content: str) -> bool:
        """Check for incomplete function definitions."""
        lines = content.splitlines()
        for i, line in enumerate(lines):
            if re.match(r'^\s*def\s+\w+\s*\(.*\)\s*:', line):
                # Found a function definition, check if it has a body
                if i == len(lines) - 1:
                    # Function at the end of the file with no body
                    return True
                
                # Check the next line for indentation
                next_line = lines[i + 1]
                if not next_line.strip() or len(next_line) <= len(line) - len(line.lstrip()):
                    # Empty or not indented - incomplete function
                    return True
        
        return False
        
    @classmethod
    def detect_duplicates(cls, original_content: str, modified_content: str) -> Tuple[bool, List[str]]:
        """
        Detect duplicated functions/classes in Python code.
        
        Args:
            original_content: Original file content
            modified_content: Modified file content
            
        Returns:
            Tuple of (has_duplicates, duplicate_identifiers)
        """
        # Extract function and class definitions from both contents
        try:
            original_functions = cls._extract_function_definitions(original_content)
            modified_functions = cls._extract_function_definitions(modified_content)
            
            # Check for duplicates
            duplicates = []
            
            # Check for duplicate functions
            for func_name, occurrences in modified_functions.items():
                if len(occurrences) > 1:
                    # Check if it was already duplicated in the original
                    original_count = len(original_functions.get(func_name, []))
                    
                    # Only flag if there are strictly MORE occurrences than in the
                    # original.  Existing repeated names (e.g. keybinding handlers
                    # named `_`, multiple `__init__`) are not new duplications.
                    #
                    # Deliberately NOT narrowed to textually identical copies:
                    # a "replace def X" hunk misapplied as an insertion leaves
                    # the old body beside the new one -- same name, different
                    # body -- and that is the commonest misplacement this check
                    # exists to catch (tests/test_diff_language_handlers.py).
                    # A diff that intentionally adds a shadowing same-named
                    # function is refused for the same reason
                    # (diff_test_cases/function_collision, expect_error).
                    if len(occurrences) > original_count:
                        line_numbers = ", ".join(str(line) for line in occurrences)
                        duplicates.append(f"{func_name} (lines {line_numbers})")
                        logger.warning(f"Function '{func_name}' appears to be duplicated after diff application at lines {line_numbers}")
            
            # The definition index includes class bodies and methods, qualified
            # by their enclosing scopes; no separate class-name-only pass.
            return bool(duplicates), duplicates
        except Exception as e:
            logger.error(f"Error detecting Python duplicates: {str(e)}")
            return False, []
            
    @classmethod
    def _are_occurrences_far_apart(cls, occurrences: List[int]) -> bool:
        """
        Check if function/method occurrences are far apart in the file.
        
        Args:
            occurrences: List of line numbers
            
        Returns:
            True if occurrences are far apart, False otherwise
        """
        if len(occurrences) < 2:
            return False
            
        # Sort the occurrences
        sorted_occurrences = sorted(occurrences)
        
        # Check if any pair of occurrences is far apart
        for i in range(len(sorted_occurrences) - 1):
            if sorted_occurrences[i+1] - sorted_occurrences[i] > 50:  # More than 50 lines apart
                return True
                
        return False
    
    @classmethod
    def _extract_function_definitions(cls, content: str) -> Dict[str, List[int]]:
        """
        Extract scope-qualified function, method and class definitions.
        
        Args:
            content: Source code content
            
        Returns:
            Qualified names mapped to definition line numbers.
        """
        functions = {}
        
        try:
            tree = ast.parse(content)

            # A def/class binds its name in the enclosing scope and creates a
            # new scope for its body. Control-flow blocks do neither.
            # Give repeated definitions distinct body scopes: existing
            # shadowed parents must not merge their unrelated local helpers.
            def _collect(parent, scope=""):
                for child in ast.iter_child_nodes(parent):
                    if isinstance(child, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                        name = f"{scope}.{child.name}" if scope else child.name
                        occurrences = functions.setdefault(name, [])
                        occurrences.append(child.lineno)
                        body_scope = name
                        if len(occurrences) > 1:
                            body_scope += f"#{len(occurrences)}"
                        # Only traverse the body, not decorators/defaults.
                        for statement in child.body:
                            _collect_statement(statement, body_scope)
                    else:
                        _collect(child, scope)

            def _collect_statement(statement, scope):
                # Wrap the statement so a def directly in a body is visited
                # by the same path as one nested inside an if/try/with.
                _collect(ast.Module(body=[statement], type_ignores=[]), scope)

            _collect(tree)
        except Exception as e:
            # Fall back to regex-based extraction if AST parsing fails
            logger.warning(f"Falling back to regex-based function extraction: {str(e)}")
            functions = cls._extract_function_definitions_regex(content)
        
        return functions
    
    @classmethod
    def _extract_function_definitions_regex(cls, content: str) -> Dict[str, List[int]]:
        """
        Extract function definitions using regex as a fallback.
        
        Args:
            content: Source code content
            
        Returns:
            Dictionary mapping function names to lists of line numbers where they appear
        """
        # Simple regex to find function and class definitions
        function_pattern = r'^\s*def\s+([a-zA-Z_][a-zA-Z0-9_]*)\s*\('
        class_pattern = r'^\s*class\s+([a-zA-Z_][a-zA-Z0-9_]*)\s*[:\(]'
        
        functions = {}
        for i, line in enumerate(content.splitlines(), 1):
            # Check for function definitions
            match = re.search(function_pattern, line)
            if match:
                func_name = match.group(1)
                if func_name not in functions:
                    functions[func_name] = []
                functions[func_name].append(i)
                continue
            
            # Check for class definitions
            match = re.search(class_pattern, line)
            if match:
                class_name = match.group(1)
                if class_name not in functions:
                    functions[class_name] = []
                functions[class_name].append(i)
        
        return functions
    
    @classmethod
    def _extract_method_definitions(cls, content: str) -> Dict[str, Dict[str, List[int]]]:
        """
        Extract method definitions within classes.
        
        Args:
            content: Source code content
            
        Returns:
            Dictionary mapping class names to dictionaries of method names and their line numbers
        """
        class_methods = {}
        
        try:
            tree = ast.parse(content)
            
            # Find all class definitions
            for node in ast.walk(tree):
                if isinstance(node, ast.ClassDef):
                    class_name = node.name
                    class_methods[class_name] = {}
                    
                    # Find all method definitions within this class
                    for child_node in ast.iter_child_nodes(node):
                        if isinstance(child_node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                            method_name = child_node.name
                            lineno = child_node.lineno
                            
                            if method_name not in class_methods[class_name]:
                                class_methods[class_name][method_name] = []
                            class_methods[class_name][method_name].append(lineno)
        except Exception as e:
            # Fall back to regex-based extraction if AST parsing fails
            logger.warning(f"Falling back to regex-based method extraction: {str(e)}")
            class_methods = cls._extract_method_definitions_regex(content)
        
        return class_methods
    
    @classmethod
    def _extract_method_definitions_regex(cls, content: str) -> Dict[str, Dict[str, List[int]]]:
        """
        Extract method definitions using regex as a fallback.
        
        Args:
            content: Source code content
            
        Returns:
            Dictionary mapping class names to dictionaries of method names and their line numbers
        """
        class_methods = {}
        current_class = None
        indentation_level = 0
        
        lines = content.splitlines()
        for i, line in enumerate(lines, 1):
            # Check for class definitions
            class_match = re.search(r'^\s*class\s+([a-zA-Z_][a-zA-Z0-9_]*)\s*[:\(]', line)
            if class_match:
                current_class = class_match.group(1)
                indentation_level = len(line) - len(line.lstrip())
                class_methods[current_class] = {}
                continue
            
            # Check for method definitions within the current class
            if current_class:
                # Check if we're still within the class based on indentation
                if line.strip() and len(line) - len(line.lstrip()) <= indentation_level:
                    # We've exited the class
                    current_class = None
                    continue
                
                # Check for method definitions
                method_match = re.search(r'^\s+def\s+([a-zA-Z_][a-zA-Z0-9_]*)\s*\(', line)
                if method_match:
                    method_name = method_match.group(1)
                    if method_name not in class_methods[current_class]:
                        class_methods[current_class][method_name] = []
                    class_methods[current_class][method_name].append(i)
        
        return class_methods
        
    @classmethod
    def enhance_match_confidence(cls, original_content: str, hunk_content: str, 
                               candidate_positions: List[Tuple[int, float]]) -> List[Tuple[int, float]]:
        """
        Enhance match confidence scores based on Python-specific context.
        
        Args:
            original_content: Original file content
            hunk_content: Content of the hunk to be applied
            candidate_positions: List of (position, confidence) tuples from fuzzy matching
            
        Returns:
            Updated list of (position, confidence) tuples with language-aware adjustments
        """
        if not candidate_positions:
            return []
            
        enhanced_candidates = []
        original_lines = original_content.splitlines()
        hunk_lines = hunk_content.splitlines()
        
        for position, confidence in candidate_positions:
            # Skip invalid positions
            if position < 0 or position >= len(original_lines):
                continue
                
            # Get the indentation level of the hunk and the target position
            hunk_indent = cls._get_indentation_level(hunk_lines[0]) if hunk_lines else 0
            target_indent = cls._get_indentation_level(original_lines[position]) if position < len(original_lines) else 0
            
            # Check if the indentation levels match
            indent_match = abs(hunk_indent - target_indent) <= 4  # Allow small differences
            
            # Check if we're inside a function or class definition
            in_function = cls._is_inside_function(original_lines, position)
            hunk_is_function = cls._is_function_definition(hunk_lines[0]) if hunk_lines else False
            
            # Adjust confidence based on context
            adjusted_confidence = confidence
            
            # Boost confidence if indentation matches
            if indent_match:
                adjusted_confidence += 0.05
                
            # Penalize if trying to insert a function inside another function
            if in_function and hunk_is_function:
                adjusted_confidence -= 0.1
                
            # Boost if inserting at the end of a function or class
            if cls._is_end_of_block(original_lines, position):
                adjusted_confidence += 0.05
                
            # Add the adjusted candidate
            enhanced_candidates.append((position, min(1.0, adjusted_confidence)))
            
        # Sort by confidence (descending)
        enhanced_candidates.sort(key=lambda x: x[1], reverse=True)
        
        return enhanced_candidates
        
    @classmethod
    def _get_indentation_level(cls, line: str) -> int:
        """Get the indentation level of a line."""
        return len(line) - len(line.lstrip())
        
    @classmethod
    def _is_inside_function(cls, lines: List[str], position: int) -> bool:
        """Check if a position is inside a function definition."""
        # Look backwards for a function definition
        indent_level = cls._get_indentation_level(lines[position]) if position < len(lines) else 0
        
        for i in range(position - 1, -1, -1):
            line = lines[i]
            line_indent = cls._get_indentation_level(line)
            
            # If we find a line with less indentation, check if it's a function definition
            if line_indent < indent_level:
                if re.match(r'^\s*def\s+', line) or re.match(r'^\s*class\s+', line):
                    return True
                indent_level = line_indent
                
            # If we reach the start of the file or an empty line, stop searching
            if line_indent == 0 and i > 0 and not lines[i-1].strip():
                break
                
        return False
        
    @classmethod
    def _is_function_definition(cls, line: str) -> bool:
        """Check if a line is a function definition."""
        return bool(re.match(r'^\s*def\s+', line))
        
    @classmethod
    def _is_end_of_block(cls, lines: List[str], position: int) -> bool:
        """Check if a position is at the end of a block (function or class)."""
        if position >= len(lines) or position == 0:
            return False
            
        current_indent = cls._get_indentation_level(lines[position])
        
        # Check if the next line has less indentation
        if position + 1 < len(lines):
            next_line = lines[position + 1]
            if not next_line.strip():  # Skip empty lines
                return False
            next_indent = cls._get_indentation_level(next_line)
            return next_indent < current_indent
            
        return False
        
    @classmethod
    def check_for_collisions(cls, original_content: str, hunk_content: str, position: int) -> Tuple[bool, Optional[str]]:
        """
        Check if applying the hunk at the given position would create collisions like duplicate functions.
        
        Args:
            original_content: Original file content
            hunk_content: Content of the hunk to be applied
            position: Position where the hunk would be applied
            
        Returns:
            Tuple of (is_safe, error_message)
        """
        # Create the modified content by applying the hunk at the given position
        original_lines = original_content.splitlines()
        hunk_lines = hunk_content.splitlines()
        
        # Insert the hunk at the given position
        modified_lines = original_lines[:position] + hunk_lines + original_lines[position:]
        modified_content = '\n'.join(modified_lines)
        
        # Check for duplicates
        has_duplicates, duplicates = cls.detect_duplicates(original_content, modified_content)
        
        if has_duplicates:
            return False, f"Applying this change would create duplicate functions: {', '.join(duplicates)}"
            
        return True, None
