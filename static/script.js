// Handle file upload form submission with AJAX
document.addEventListener('DOMContentLoaded', function() {
    const form = document.querySelector('form[action="/upload"]');
    const loadingDiv = document.querySelector('.loading');

    if (form) {
        form.addEventListener('submit', function(e) {
            e.preventDefault(); // Prevent default form submission

            const formData = new FormData(form);
            const fileInput = form.querySelector('input[type="file"]');

            // Basic client-side validation
            if (!fileInput.files || fileInput.files.length === 0) {
                alert('Please select a file to upload.');
                return;
            }

            // Show loading indicator
            if (loadingDiv) {
                loadingDiv.style.display = 'block';
            }

            // Disable submit button
            const submitBtn = form.querySelector('button[type="submit"]');
            if (submitBtn) {
                submitBtn.disabled = true;
                submitBtn.textContent = 'Processing...';
            }

            // Send AJAX request
            fetch('/upload', {
                method: 'POST',
                body: formData
            })
            .then(response => response.json())
            .then(data => {
                if (data.error) {
                    alert('Error: ' + data.error);
                    // Re-enable form
                    if (submitBtn) {
                        submitBtn.disabled = false;
                        submitBtn.textContent = 'Upload and Process History';
                    }
                    if (loadingDiv) {
                        loadingDiv.style.display = 'none';
                    }
                } else if (data.next_url) {
                    // Success - redirect to next page
                    window.location.href = data.next_url;
                } else {
                    alert('Unexpected response from server');
                    // Re-enable form
                    if (submitBtn) {
                        submitBtn.disabled = false;
                        submitBtn.textContent = 'Upload and Process History';
                    }
                    if (loadingDiv) {
                        loadingDiv.style.display = 'none';
                    }
                }
            })
            .catch(error => {
                console.error('Upload error:', error);
                alert('An error occurred during upload. Please try again.');
                // Re-enable form
                if (submitBtn) {
                    submitBtn.disabled = false;
                    submitBtn.textContent = 'Upload and Process History';
                }
                if (loadingDiv) {
                    loadingDiv.style.display = 'none';
                }
            });
        });
    }
});
